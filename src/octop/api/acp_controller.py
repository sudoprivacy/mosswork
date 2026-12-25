"""Private, owner-mapped ACP dashboard adapter. Never mount on the public app."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import stat
import uuid
from contextlib import ExitStack, aclosing, contextmanager
from pathlib import Path
from typing import Any, Literal

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import StreamingResponse
from langchain_core.messages import HumanMessage
from pydantic import BaseModel, ConfigDict, Field

from octop.infra.agents.acp_chat import AcpSelection, DashboardPrompt
from octop.infra.errors import MossworkError
from octop.infra.history.reader import read_page
from octop.infra.users.expert_access import ExpertAccess


class Contract(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_min_length=1)


class Selection(Contract):
    agent_id: str
    thread_id: str


class History(Selection):
    offset: int = Field(default=0, ge=0, le=1_000_000)


class Turn(Selection):
    prompt: str = Field(max_length=131072)


class Action(Selection):
    request_id: str


class Decision(Action):
    choice: Literal["allow_once", "reject_once", "allow_always", "reject_always"]


class Memory(Selection):
    op: Literal["list", "read"]
    id: str | None = None


class Grant(Contract):
    tenant: int = Field(gt=0)
    user: int = Field(gt=0)
    owner: int = Field(gt=0)
    agents: list[str] = Field(min_length=1)


def _grants(path: Path) -> dict[tuple[int, int], Grant]:
    result = {}
    owners = set()
    rows = json.loads(path.read_bytes())
    if not isinstance(rows, list):
        raise ValueError("Expected owner mappings")
    for raw in rows:
        grant = Grant.model_validate(raw)
        key = grant.tenant, grant.user
        if key in result or grant.owner in owners or len(set(grant.agents)) != len(grant.agents):
            raise ValueError("Ambiguous owner mapping")
        result[key] = grant
        owners.add(grant.owner)
    return result


def _event(kind: str, **payload: Any) -> str:
    return f"event: {kind}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"


def private_app(server: Any, grants: Path) -> FastAPI:
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
    registry = server.app_runtime.agent_registry
    pending = {}
    turns = {}

    def principal(request: Request) -> Grant:
        try:
            key = (
                int(request.headers["X-Enterprise-Tenant"]),
                int(request.headers["X-Enterprise-User"]),
            )
            return _grants(grants)[key]
        except (KeyError, ValueError, OSError):
            raise HTTPException(403, "No verified owner mapping") from None

    def resolve(request: Request, selected: Selection):
        grant = principal(request)
        repos = server.services.repos
        try:
            if selected.agent_id not in grant.agents:
                raise PermissionError
            ExpertAccess(repos).assert_use(grant.owner, selected.agent_id)
            conn = repos.acp_repo.resolve(selected.agent_id, selected.thread_id, grant.owner)
            if not conn.session_id:
                raise PermissionError
            return grant.owner, selected.agent_id, selected.thread_id, conn
        except (PermissionError, MossworkError):
            raise HTTPException(404, "Bound ACP session unavailable") from None

    async def reauthorize(request: Request, body: Selection, key):
        if await asyncio.to_thread(resolve, request, body) != key:
            raise HTTPException(409, "ACP conversation changed")

    def select(request: Request, body: Selection, key) -> AcpSelection:
        return AcpSelection(
            body.thread_id, key[3], lambda: reauthorize(request, body, key), asyncio.Event()
        )

    @app.get("/sessions")
    def sessions(request: Request):
        grant = principal(request)
        repos = server.services.repos
        items = []
        for agent in grant.agents:
            try:
                ExpertAccess(repos).assert_use(grant.owner, agent)
            except MossworkError:
                continue
            items.extend(repos.acp_repo.owned_acp_sessions(agent, grant.owner))
        return {"items": items}

    @app.post("/history")
    async def history(request: Request, body: History):
        key = await asyncio.to_thread(resolve, request, body)
        _, agent, thread, _ = key
        archive = server.app_runtime.history_archive
        limit = 50
        if archive is not None:
            page = await read_page(
                archive, registry, agent, thread, limit=limit, offset=body.offset
            )
            wires, more = page["messages"], page["has_more"]
        else:
            repo = server.services.thread_message_repo
            if await asyncio.to_thread(repo.projection_status, thread) != "ready":
                raise HTTPException(409, "Thread history pending")
            rows, more = await asyncio.to_thread(repo.page, thread, limit=limit, offset=body.offset)
            wires = [json.loads(row.message_json) for row in rows]
        # Reuse the dashboard projection. Never expose tool arguments, memory,
        # private thinking, or native session metadata to the transcript viewer.
        items = []
        for wire in wires:
            role = {"human": "user", "ai": "assistant"}.get(wire.get("type"))
            content = wire.get("data", {}).get("content")
            if isinstance(content, list):
                content = "".join(
                    b if isinstance(b, str) else b["text"]
                    for b in content
                    if isinstance(b, str)
                    or (
                        isinstance(b, dict)
                        and b.get("type") == "text"
                        and isinstance(b.get("text"), str)
                    )
                )
            if role and isinstance(content, str) and content:
                items.append({"role": role, "text": content})
        await reauthorize(request, body, key)
        return {"items": items, "next_offset": body.offset + len(wires) if more else None}

    @app.post("/memory")
    async def memory(request: Request, body: Memory):
        key = await asyncio.to_thread(resolve, request, body)
        owner, agent, _, _ = key
        if (body.op == "read") != bool(body.id):
            raise HTTPException(422)
        result = await registry.manage_native_memory(
            agent,
            owner,
            body.model_dump(include={"op", "id"}, exclude_none=True),
            selection=select(request, body, key),
        )
        await reauthorize(request, body, key)
        return result

    @app.post("/decision")
    async def decision(request: Request, body: Decision):
        key = await asyncio.to_thread(resolve, request, body)
        record = pending.get((key, body.request_id))
        if not record or record[0].done() or body.choice not in record[1]:
            raise HTTPException(409, "Review expired or choice unavailable")
        record[0].set_result(body.choice)
        return {"accepted": True}

    @app.post("/stop")
    async def stop(request: Request, body: Action):
        key = await asyncio.to_thread(resolve, request, body)
        current = turns.get(key)
        if not current or current[0] != body.request_id:
            raise HTTPException(409, "Turn no longer active")
        current[1].set()
        for (target, _), (future, _) in list(pending.items()):
            if target == key and not future.done():
                future.set_result(None)
        return {"requested": True}

    @app.post("/turn")
    async def turn(request: Request, body: Turn):
        if not body.prompt.strip():
            raise HTTPException(422)
        key = await asyncio.to_thread(resolve, request, body)
        owner, agent, thread, _ = key
        if key in turns:
            raise HTTPException(409, "Turn already active")
        turn_id = uuid.uuid4().hex
        queue: asyncio.Queue[str | None] = asyncio.Queue(64)

        selection = select(request, body, key)

        async def review(tool: str, details: str, choices: tuple[str, ...]) -> str | None:
            await selection.reauthorize()
            if selection.stop.is_set():
                return None
            identity = uuid.uuid4().hex
            future = asyncio.get_running_loop().create_future()
            pending[key, identity] = future, choices
            try:
                await queue.put(
                    _event(
                        "tool_review",
                        tool=tool,
                        details=details,
                        choices=choices,
                        request_id=identity,
                    )
                )
                async with asyncio.timeout(120):
                    result = await future
                await selection.reauthorize()
                return result
            except TimeoutError:
                return None
            finally:
                pending.pop((key, identity), None)
                if not selection.stop.is_set():
                    await queue.put(_event("tool_review_closed", request_id=identity))

        async def produce():
            prompt = DashboardPrompt(owner, body.prompt, review, selection=selection)
            payload = {
                "thread_id": thread,
                "dashboard_prompt": prompt,
                "messages": [HumanMessage(content=body.prompt)],
            }
            try:
                await selection.reauthorize()
                frames = server.app_runtime.gateway.processor.record_harness_turn(
                    registry.stream(agent, payload),
                    agent_id=agent,
                    thread_id=thread,
                    request=payload,
                    resume=False,
                )
                reason = None
                async with aclosing(frames):
                    async for frame in frames:
                        if frame["type"] == "token":
                            await queue.put(_event("token_delta", delta=frame["content"]))
                        if frame["type"] == "acp_end":
                            reason = frame["reason"]
                if not reason:
                    raise RuntimeError("Missing ACP terminal event")
                await queue.put(
                    _event(
                        "run_completed" if reason == "end_turn" else "run_stopped",
                        reason=reason,
                    )
                )
            except Exception:
                await queue.put(_event("run_failed", error="ACP turn not confirmed"))
            await queue.put(None)

        async def events():
            if key in turns:
                yield _event("run_failed", error="Session already active")
                return
            turns[key] = turn_id, selection.stop
            task = asyncio.create_task(produce())
            try:
                yield _event("run_started", request_id=turn_id)
                while (item := await queue.get()) is not None:
                    yield item
            finally:
                selection.stop.set()
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                turns.pop(key, None)

        return StreamingResponse(
            events(),
            media_type="text/event-stream",
            headers={"X-Accel-Buffering": "no", "Cache-Control": "no-store"},
        )

    return app


@contextmanager
def _listener_path(path: Path):
    """Serialize restarts and recover only a refused, controller-owned socket."""
    import fcntl

    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            existing = path.lstat()
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISSOCK(existing.st_mode) or existing.st_uid != os.geteuid():
                raise FileExistsError(path)
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                probe.setblocking(False)
                try:
                    probe.connect(str(path))
                except ConnectionRefusedError:
                    path.unlink()
                else:
                    raise FileExistsError(path)
        yield
    finally:
        os.close(directory)


class Controller:
    """One private listener in the process that owns the session registry."""

    def __init__(self, server: Any, directory: Path) -> None:
        info = directory.lstat()
        if (
            not directory.is_absolute()
            or not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.geteuid()
            or info.st_mode & 0o027
        ):
            raise ValueError("Controller requires an operator-owned private directory")
        grants = directory / "owners.json"
        _grants(grants)
        self.path = directory / "controller.sock"
        self.server = uvicorn.Server(
            uvicorn.Config(
                private_app(server, grants),
                lifespan="off",
                ws="none",
                access_log=False,
                log_config=None,
            )
        )
        self._resources = ExitStack()

    async def start(self):
        with ExitStack() as resources:
            resources.enter_context(_listener_path(self.path))
            self.sock = resources.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM))
            self.sock.bind(str(self.path))
            resources.callback(self.path.unlink, missing_ok=True)
            self.path.chmod(0o660)
            self.server.config.load()
            self.server.lifespan = self.server.config.lifespan_class(self.server.config)
            await self.server.startup(sockets=[self.sock])
            self._resources = resources.pop_all()

    async def close(self):
        try:
            await self.server.shutdown(sockets=[self.sock])
        finally:
            self._resources.close()
