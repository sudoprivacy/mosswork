"""Admin endpoints for starting an evaluation and reading its output."""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager, suppress
from functools import partial
from pathlib import Path as FilePath
from typing import Annotated, Any, Literal, cast
from uuid import uuid4

import httpx
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Path, Query, Request
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field, model_validator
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
from octop.infra.agent_eval.workbench.adapter import Progress, ToolSpec
from octop.infra.agent_eval.workbench.catalog import (
    DailyVisits,
    WorkBenchCatalog,
    WorkBenchUnavailable,
)
from octop.infra.agent_eval.workbench.online import (
    Expert,
    Profile,
    RunSummary,
    SessionDisplay,
    WorkBenchEvaluationBusy,
    WorkBenchOnlineEvaluations,
    evaluate,
    experts,
    profiles,
)
from octop.infra.agent_eval.workbench.online import (
    Outcome as WorkBenchOutcome,
)
from octop.infra.agents.providers.store import ProviderStore
from octop.infra.errors import ErrorCode, MossworkError
from octop.infra.execution.runtime_grants import GRANT_HEADER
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
        workbench = getattr(app.state, "workbench_evaluations", None)
        if isinstance(workbench, WorkBenchOnlineEvaluations):
            await workbench.close()


router = APIRouter(lifespan=_lifespan)
workbench_router = APIRouter()
worker_router = APIRouter()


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


class WorkBenchSnapshot(RunReference):
    state: WorkBenchOutcome
    manifest: str
    journal: str


class WorkBenchAssignment(BaseModel):
    task_id: str = Field(min_length=1, max_length=120)
    agent_ids: list[str] = Field(min_length=1, max_length=2)


class StartWorkBenchEvaluation(BaseModel):
    dataset_revision: str = Field(min_length=1, max_length=128)
    task_ids: list[str] = Field(min_length=1, max_length=2000)
    assignments: list[WorkBenchAssignment] = Field(min_length=1, max_length=2000)
    repeat: int = Field(default=1, ge=1, le=3)
    concurrency: int = Field(default=2, ge=1, le=16)
    timeout_seconds: float = Field(default=300, ge=10, le=3600)

    @model_validator(mode="after")
    def validate_assignments(value: StartWorkBenchEvaluation) -> StartWorkBenchEvaluation:
        task_ids = set(value.task_ids)
        assignment_ids = [assignment.task_id for assignment in value.assignments]
        if len(task_ids) != len(value.task_ids):
            raise ValueError("task_ids must be unique")
        if len(set(assignment_ids)) != len(assignment_ids):
            raise ValueError("each task may have only one assignment entry")
        if set(assignment_ids) != task_ids:
            raise ValueError("every selected task must have one assignment entry")
        if any(
            len(set(assignment.agent_ids)) != len(assignment.agent_ids)
            for assignment in value.assignments
        ):
            raise ValueError("an expert cannot be assigned twice to one task")
        return value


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


def _workbench_evaluations(request: Request) -> WorkBenchOnlineEvaluations:
    return cast(WorkBenchOnlineEvaluations, request.app.state.workbench_evaluations)


def _workbench_catalog(request: Request) -> WorkBenchCatalog:
    catalog = getattr(request.app.state, "workbench_catalog", None)
    if not isinstance(catalog, WorkBenchCatalog):
        raise HTTPException(status_code=503, detail="WorkBench is not configured")
    return catalog


def install(app: FastAPI, root: FilePath) -> None:
    evaluations = OnlineEvaluations(root / "agent-evals")
    app.state.online_evaluations = evaluations
    app.include_router(router, prefix=PREFIX, tags=["agent-eval"])
    install_workbench(app, root)


def install_workbench(app: FastAPI, root: FilePath, *, worker: bool = False) -> None:
    bundled = FilePath("/opt/workbench")
    default = bundled if bundled.is_dir() else FilePath("output/workbench")
    catalog_root = FilePath(os.environ.get("MOSSWORK_WORKBENCH_ROOT") or default)
    try:
        catalog = WorkBenchCatalog(catalog_root)
    except (WorkBenchUnavailable, OSError, ValueError, KeyError):
        catalog = None
    app.state.workbench_catalog = catalog
    if worker:
        app.include_router(worker_router, prefix="/api/agents", tags=["agent-eval"])
        return
    app.state.workbench_evaluations = WorkBenchOnlineEvaluations(
        root / "agent-evals-workbench", catalog
    )
    app.include_router(workbench_router, prefix=f"{PREFIX}/workbench", tags=["agent-eval"])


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


@workbench_router.get("/datasets", summary="Read the configured WorkBench dataset")
async def workbench_dataset(request: Request, user: Any = Depends(admin)) -> dict[str, Any]:
    catalog = _workbench_catalog(request)
    return {
        "name": "workbench",
        "revision": catalog.revision,
        "categories": catalog.category_counts(),
    }


@workbench_router.get(
    "/sessions/{thread_id}", summary="Read the evaluation context of an expert session"
)
async def workbench_session(
    thread_id: RunId, request: Request, user: Any = Depends(admin)
) -> SessionDisplay:
    display = await offload(_workbench_evaluations(request).session_display, user.id, thread_id)
    if display is None:
        raise MossworkError.localized(ErrorCode.NOT_FOUND)
    return display


@workbench_router.get(
    "/datasets/{revision}/tools",
    summary="List simulated tools available to every WorkBench task",
    description="Reads the WorkBench tool definitions without calling a model or running a task. "
    "The model receives model_name. The simulation uses name. Writes affect simulated data only.",
)
async def workbench_tools(
    revision: str, request: Request, user: Any = Depends(admin)
) -> list[ToolSpec]:
    if revision != _workbench_catalog(request).revision:
        raise HTTPException(status_code=404, detail="WorkBench dataset revision not found")
    try:
        return await _workbench_evaluations(request).tools()
    except (WorkBenchUnavailable, OSError, TimeoutError, ValueError) as exc:
        raise HTTPException(status_code=503, detail="WorkBench tools unavailable") from exc


@workbench_router.get(
    "/datasets/{revision}/analytics", summary="Get daily aggregates for WorkBench chart previews"
)
async def workbench_analytics(
    revision: str, request: Request, user: Any = Depends(admin)
) -> list[DailyVisits]:
    catalog = _workbench_catalog(request)
    if revision != catalog.revision:
        raise MossworkError.localized(ErrorCode.NOT_FOUND)
    return await offload(lambda: catalog.daily_visits)


@workbench_router.get("/datasets/{revision}/categories", summary="List WorkBench task categories")
async def workbench_categories(
    revision: str, request: Request, user: Any = Depends(admin)
) -> list[dict[str, Any]]:
    catalog = _workbench_catalog(request)
    if revision != catalog.revision:
        raise HTTPException(status_code=404, detail="WorkBench dataset revision not found")
    return catalog.category_counts()


@workbench_router.get("/datasets/{revision}/tasks", summary="List WorkBench tasks")
async def workbench_tasks(
    revision: str,
    request: Request,
    category: list[str] = Query(default=[]),
    q: str = Query(default="", max_length=200),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=200),
    user: Any = Depends(admin),
) -> dict[str, Any]:
    catalog = _workbench_catalog(request)
    if revision != catalog.revision:
        raise HTTPException(status_code=404, detail="WorkBench dataset revision not found")
    items, total = catalog.list_tasks(
        categories=set(category) if category else None,
        query=q,
        page=page,
        page_size=page_size,
    )
    return {"items": items, "total": total, "page": page, "page_size": page_size}


@workbench_router.get("/datasets/{revision}/tasks/{task_id}", summary="Read a WorkBench task")
async def workbench_task(
    revision: str, task_id: str, request: Request, user: Any = Depends(admin)
) -> dict[str, Any]:
    catalog = _workbench_catalog(request)
    if revision != catalog.revision:
        raise HTTPException(status_code=404, detail="WorkBench dataset revision not found")
    task = catalog.get_task(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="WorkBench task not found")
    return task.public()


@workbench_router.get("/experts", summary="List the administrator’s WorkBench experts")
async def workbench_experts(
    request: Request, user: Any = Depends(admin), server: Any = Depends(get_server)
) -> list[Expert]:
    if not hasattr(request.app.state, "workbench_route"):
        return await offload(experts, server, user.id)
    rows = await management_read(server, server.services.agent_repo.list_by_user, user.id)

    async def lookup(agent_id: str) -> Expert:
        try:
            data = await worker_request(request, user, agent_id)
            return Expert.model_validate(data)
        except (httpx.HTTPError, MossworkError, ValueError):
            return Expert(agent_id=agent_id, name=names[agent_id], model=None, available=False)

    names = {row.agent_id: row.name for row in rows if row.enabled and row.kind == "expert"}
    return await asyncio.gather(*(lookup(agent_id) for agent_id in names))


@workbench_router.get("/runs", summary="List the administrator’s recent WorkBench runs")
async def workbench_history(request: Request, user: Any = Depends(admin)) -> list[RunSummary]:
    return await offload(_workbench_evaluations(request).history, user.id)


@workbench_router.post("/runs/{run_id}/cancel", summary="Cancel an active WorkBench run")
async def cancel_workbench_run(run_id: RunId, request: Request, user: Any = Depends(admin)) -> None:
    evaluations = _workbench_evaluations(request)
    if evaluations.active != (user.id, run_id):
        raise MossworkError.localized(ErrorCode.NOT_FOUND)
    await evaluations.close()


@workbench_router.post("/runs", status_code=202, summary="Run selected WorkBench tasks")
async def start_workbench_run(
    body: StartWorkBenchEvaluation,
    request: Request,
    user: Any = Depends(admin),
    server: Any = Depends(get_server),
) -> RunReference:
    catalog = _workbench_catalog(request)
    if body.dataset_revision != catalog.revision:
        raise HTTPException(status_code=409, detail="WorkBench dataset revision changed")
    evaluations = _workbench_evaluations(request)
    assignments = {item.task_id: item.agent_ids for item in body.assignments}
    try:
        remote = None
        if hasattr(request.app.state, "workbench_route"):
            ids = {agent for assigned in assignments.values() for agent in assigned}
            remote = {agent: await remote_profile(request, user, agent, catalog) for agent in ids}
        run_id = await evaluations.start(
            server,
            user.id,
            tasks=body.task_ids,
            assignments=assignments,
            repeat=body.repeat,
            concurrency=body.concurrency,
            timeout=body.timeout_seconds,
            remote_profiles=remote,
        )
    except WorkBenchEvaluationBusy as exc:
        raise MossworkError.localized(ErrorCode.AGENT_BUSY) from exc
    except WorkBenchUnavailable as exc:
        raise HTTPException(status_code=409, detail="WorkBench dataset revision changed") from exc
    except (KeyError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return RunReference(run_id=run_id)


@workbench_router.get("/runs/latest", summary="Find the latest WorkBench run")
async def latest_workbench_run(request: Request, user: Any = Depends(admin)) -> RunReference | None:
    evaluations = _workbench_evaluations(request)
    run_id = await offload(evaluations.latest, user.id)
    return RunReference(run_id=run_id) if run_id else None


@workbench_router.get("/runs/{run_id}", summary="Read WorkBench run progress")
async def get_workbench_run(
    run_id: RunId, request: Request, user: Any = Depends(admin)
) -> WorkBenchSnapshot:
    evaluations = _workbench_evaluations(request)
    snapshot = await offload(evaluations.snapshot, user.id, run_id)
    if snapshot is None:
        raise MossworkError.localized(ErrorCode.NOT_FOUND)
    state, manifest, journal = snapshot
    return WorkBenchSnapshot(run_id=run_id, state=state, manifest=manifest, journal=journal)


@workbench_router.get(
    "/runs/{run_id}/files/{name:path}", summary="Download a WorkBench result file"
)
async def get_workbench_file(
    run_id: RunId, name: str, request: Request, user: Any = Depends(admin)
) -> FileResponse:
    evaluations = _workbench_evaluations(request)
    path = await offload(evaluations.file, user.id, run_id, name)
    if path is None:
        raise MossworkError.localized(ErrorCode.NOT_FOUND)
    return FileResponse(path, filename=path.name, media_type="application/octet-stream")


class WorkerAttempt(BaseModel):
    attempt_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    task_id: str = Field(max_length=120)
    revision: str
    prompt_hash: str
    model: str
    timeout: float = Field(ge=10, le=3600)
    stream: bool = False


async def worker_request(
    request: Request,
    user: Any,
    agent_id: str,
    body: WorkerAttempt | None = None,
    progress: Progress | None = None,
) -> dict[str, Any]:
    token = extract_raw_token(authorization=request.headers.get("authorization"), access_token=None)
    if (
        not token
        or not agent_id.isascii()
        or not agent_id.replace("-", "").replace("_", "").isalnum()
    ):
        raise ValueError("expert_unavailable")
    path = f"/api/agents/{agent_id}/workbench"
    method = "POST" if body else "GET"
    origin, grant = await request.app.state.workbench_route(
        path, method, user, {}, request.headers, token
    )
    headers = {"Authorization": f"Bearer {token}"}
    if grant:
        headers[GRANT_HEADER] = grant
    client = request.app.state.runtime_client
    async with client.stream(
        method,
        origin + path,
        headers=headers,
        json=body.model_dump() if body else None,
        timeout=httpx.Timeout(body.timeout + 15 if body else 30, connect=3),
    ) as response:
        if not response.is_success:
            raise ValueError("expert_unavailable")
        if progress is None or response.headers.get("content-type") != "application/x-ndjson":
            await response.aread()
            return cast(dict[str, Any], response.json())
        async for line in response.aiter_lines():
            event = json.loads(line)
            if event["event"] == "finished":
                return cast(dict[str, Any], event["result"])
            await progress(event)
        raise WorkBenchUnavailable("Worker stream ended before verification")


async def remote_profile(
    request: Request, user: Any, agent_id: str, catalog: WorkBenchCatalog
) -> Profile:
    data = await worker_request(request, user, agent_id)
    expert = Expert.model_validate(data)
    if not expert.available or not expert.model or data.get("revision") != catalog.revision:
        raise ValueError("expert_unavailable")
    model = expert.model
    prompt_hash = data["prompt_sha256"]

    async def run(
        task_id: str, attempt_id: str, timeout: float, progress: Progress
    ) -> dict[str, Any]:
        return await worker_request(
            request,
            user,
            agent_id,
            WorkerAttempt(
                task_id=task_id,
                attempt_id=attempt_id,
                revision=catalog.revision,
                prompt_hash=prompt_hash,
                model=model,
                timeout=timeout,
                stream=True,
            ),
            progress,
        )

    return Profile(expert, "", None, data["settings"], data["max_iters"], prompt_hash, run)


@worker_router.get("/{agent_id}/workbench", summary="Read the local expert evaluation profile")
async def worker_profile(
    agent_id: str, request: Request, user: Any = Depends(admin), server: Any = Depends(get_server)
) -> dict[str, Any]:
    catalog = _workbench_catalog(request)
    try:
        profile = (await profiles(server, user.id, {agent_id}))[agent_id]
    except ValueError as exc:
        raise HTTPException(status_code=409, detail="expert_unavailable") from exc
    return {**profile.metadata(), "revision": catalog.revision}


@worker_router.post("/{agent_id}/workbench", summary="Evaluate one task on its expert's worker")
async def worker_attempt(
    agent_id: str,
    body: WorkerAttempt,
    request: Request,
    user: Any = Depends(admin),
    server: Any = Depends(get_server),
) -> Any:
    catalog = _workbench_catalog(request)
    task = catalog.get_task(body.task_id)
    if task is None or catalog.revision != body.revision:
        raise HTTPException(status_code=409, detail="dataset_changed")
    await offload(catalog.check_files)
    profile = (await profiles(server, user.id, {agent_id}))[agent_id]
    if (
        profile.metadata()["prompt_sha256"] != body.prompt_hash
        or profile.expert.model != body.model
    ):
        raise HTTPException(status_code=409, detail="expert_changed")
    result: dict[str, Any] = {}
    key = {"agent_id": agent_id, "attempt_id": body.attempt_id or uuid4().hex}

    async def run(progress: Progress) -> None:
        async with asyncio.timeout(body.timeout):
            await evaluate(server, user.id, key, task, profile, catalog, result, progress)

    if not body.stream:

        async def discard(event: dict[str, Any]) -> None:
            pass

        await run(discard)
        return result

    async def events() -> AsyncIterator[str]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

        async def execute() -> None:
            try:
                await run(queue.put)
            finally:
                queue.put_nowait({"event": "finished", "result": result})

        running = asyncio.create_task(execute())
        try:
            while True:
                event = await queue.get()
                if event["event"] == "finished":
                    await running
                    yield json.dumps(event, ensure_ascii=False) + "\n"
                    return
                yield json.dumps(event, ensure_ascii=False) + "\n"
        finally:
            running.cancel()
            await asyncio.gather(running, return_exceptions=True)

    return StreamingResponse(events(), media_type="application/x-ndjson")
