"""Admin endpoints for starting an evaluation and reading its output."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager, suppress
from functools import partial
from pathlib import Path as FilePath
from typing import Annotated, Any, Literal, cast

import httpx
from fastapi import APIRouter, Depends, FastAPI, Path, Query, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from starlette.types import Message

from octop.api.common.reads import management_read
from octop.api.deps import extract_raw_token, get_server, require_admin
from octop.infra.agent_eval.online import (
    EvaluationBusy,
    EvaluationSummary,
    OnlineEvaluations,
    Outcome,
)
from octop.infra.agent_eval.transport import TestServer
from octop.infra.agents.providers.store import ProviderStore
from octop.infra.errors import ErrorCode, MossworkError
from octop.infra.utils.asyncio import offload

PREFIX = "/api/admin/agent-eval"
admin = require_admin()
RunId = Annotated[str, Path(pattern=r"^[a-f0-9]{32}$")]


@asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
    try:
        yield
    finally:
        await app.state.online_evaluations.close()


router = APIRouter(lifespan=_lifespan)


class StartEvaluation(BaseModel):
    model: str = Field(
        pattern=r"^[^/\s]+/\S+$", max_length=240, description="Enabled chat model ref"
    )
    suite: Literal["quick", "full"] = "quick"
    repeat: int = Field(default=1, ge=1, le=3, description="Attempts per case and version")


class RunReference(BaseModel):
    run_id: str


class RunSnapshot(RunReference):
    state: Outcome
    manifest: str | None
    journal: str | None


async def _local_frames(
    app: FastAPI, url: httpx.URL, payload: dict[str, Any]
) -> AsyncGenerator[dict[str, Any], None]:
    """Drive the product's WebSocket through its ASGI entry point."""
    messages: asyncio.Queue[Message] = asyncio.Queue(maxsize=32)
    closed = asyncio.Event()
    received = 0

    async def receive() -> dict[str, Any]:
        nonlocal received
        received += 1
        if received == 1:
            return {"type": "websocket.connect"}
        if received == 2 and not closed.is_set():
            return {"type": "websocket.receive", "text": json.dumps(payload)}
        await closed.wait()
        return {"type": "websocket.disconnect", "code": 1000}

    async def serve() -> None:
        await app(
            {
                "type": "websocket",
                "asgi": {"version": "3.0", "spec_version": "2.3"},
                "scheme": "ws",
                "path": url.path,
                "raw_path": url.path.encode(),
                "query_string": url.query,
                "headers": [(b"host", b"evaluation.local")],
                "client": ("127.0.0.1", 0),
                "server": ("evaluation.local", 80),
                "subprotocols": [],
            },
            receive,
            messages.put,
        )

    task = asyncio.create_task(serve())
    message_task: asyncio.Task[Message] | None = None
    try:
        while True:
            message_task = asyncio.create_task(messages.get())
            await asyncio.wait((task, message_task), return_when=asyncio.FIRST_COMPLETED)
            if not message_task.done():
                task.result()
                break
            frame = message_task.result()
            kind = frame["type"]
            if kind == "websocket.close":
                break
            if kind == "websocket.send":
                body = json.loads(frame["text"])
                if isinstance(body, dict):
                    yield body
    finally:
        closed.set()
        if message_task is not None and not message_task.done():
            message_task.cancel()
            await asyncio.gather(message_task, return_exceptions=True)
        with suppress(TimeoutError):
            await asyncio.wait_for(task, 1)


@asynccontextmanager
async def _session(app: FastAPI, token: str) -> AsyncIterator[TestServer]:
    url = httpx.URL("http://evaluation.local")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url=url,
        headers={"Authorization": f"Bearer {token}"},
    ) as client:
        yield TestServer(client, url, token, frames=partial(_local_frames, app))


def _evaluations(request: Request) -> OnlineEvaluations:
    return cast(OnlineEvaluations, request.app.state.online_evaluations)


def install(app: FastAPI, root: FilePath) -> None:
    evaluations = OnlineEvaluations(root / "agent-evals")
    app.state.online_evaluations = evaluations
    app.include_router(router, prefix=PREFIX, tags=["agent-eval"])


@router.post("/runs", status_code=202, summary="Run the packaged Agent evaluation")
async def start_run(
    body: StartEvaluation,
    request: Request,
    user: Any = Depends(admin),
    server: Any = Depends(get_server),
) -> RunReference:
    token = extract_raw_token(authorization=request.headers.get("authorization"), access_token=None)
    if not token:
        raise MossworkError.localized(ErrorCode.AUTH_FAILED)
    model_usable = ProviderStore(server.services.provider_repo).is_model_ref_usable
    if not await management_read(server, model_usable, body.model):
        raise MossworkError.localized(
            ErrorCode.SLASH_BAD_ARGS, details={"reason": "evaluation_model_unavailable"}
        )
    try:
        run_id = _evaluations(request).start(
            user.id,
            model=body.model,
            suite=body.suite,
            repeat=body.repeat,
            session=_session(request.app, token),
        )
    except EvaluationBusy as exc:
        raise MossworkError.localized(ErrorCode.AGENT_BUSY) from exc
    return RunReference(run_id=run_id)


@router.get("/runs", summary="List the signed-in administrator's recent evaluations")
async def recent_runs(
    request: Request, user: Any = Depends(admin), limit: int = Query(20, ge=1, le=50)
) -> list[EvaluationSummary]:
    return await offload(_evaluations(request).history, user.id, limit)


@router.get("/runs/latest", summary="Find the signed-in administrator's latest evaluation")
async def latest_run(request: Request, user: Any = Depends(admin)) -> RunReference | None:
    run_id = await offload(_evaluations(request).latest, user.id)
    return RunReference(run_id=run_id) if run_id else None


@router.get("/runs/{run_id}", summary="Read live progress and assertion results")
async def get_run(run_id: RunId, request: Request, user: Any = Depends(admin)) -> RunSnapshot:
    snapshot = await offload(_evaluations(request).snapshot, user.id, run_id)
    if snapshot is None:
        raise MossworkError.localized(ErrorCode.NOT_FOUND)
    state, manifest, journal = snapshot
    return RunSnapshot(run_id=run_id, state=state, manifest=manifest, journal=journal)


@router.get("/runs/{run_id}/files/{name:path}", summary="Download an evaluation report or artifact")
async def get_file(
    run_id: RunId, name: str, request: Request, user: Any = Depends(admin)
) -> FileResponse:
    path = await offload(_evaluations(request).file, user.id, run_id, name)
    if path is None:
        raise MossworkError.localized(ErrorCode.NOT_FOUND)
    return FileResponse(path, filename=path.name, media_type="application/octet-stream")
