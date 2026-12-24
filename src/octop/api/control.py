"""Management HTTP surface shared by independent runtime hosts."""

import logging
import re
from functools import cache
from typing import Any, Literal

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Response
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field
from starlette.routing import compile_path

from octop.api.app import _install_exception_handlers
from octop.api.common.reads import management_read
from octop.api.deps import current_user, require_admin, resolve_user_from_token
from octop.api.middleware.jwt_auth import install as install_jwt_auth
from octop.api.routers import (
    auth,
    auth_ldap,
    auth_oauth,
    auth_oidc,
    executions,
    expert_assignments,
    invites,
    settings,
    setup,
    user_roles,
    users,
)
from octop.api.routers.canonical_auth import build_identity_status_router
from octop.api.routers.chat import control_history
from octop.api.routers.resource_monitoring import resource_monitoring_read
from octop.api.routers.resource_monitoring import router as resource_monitoring_router
from octop.branding import SERVER_NAME
from octop.infra.execution.control_tasks import (
    authorize_instance,
    record_pause,
    recover_approval,
    submit_text,
    transition_receipt,
    worker_claim,
)
from octop.infra.execution.enrollment import authorized_worker, dynamic_workers, enroll
from octop.infra.execution.runtime_grants import issue_runtime_grant
from octop.infra.execution.sandbox_usage import attach_samples
from octop.infra.execution.service import ExecutionConflict
from octop.infra.market.packages import MAX_BYTES
from octop.infra.utils.immutable_files import read_object

logger = logging.getLogger(__name__)
_ENROLLMENT_REASONS = {
    "invalid_worker_join_code",
    "worker_join_code_expired",
    "worker_site_or_version_mismatch",
    "worker_site_mismatch",
    "worker_upgrade_in_progress",
    "worker_identity_conflict",
    "executor_stop_unconfirmed",
    "sandbox_memory_exhausted",
    "execution_capacity_exceeded",
    "workspace_migration_required",
    "execution_payload_too_large",
}


class TaskSubmission(BaseModel):
    model_config = ConfigDict(extra="forbid")
    agent_id: str = Field(min_length=1, max_length=128)
    thread_id: str = Field(min_length=1, max_length=128)
    request_id: str = Field(min_length=1, max_length=200)
    text: str = Field(min_length=1, max_length=64000)


class TaskAccepted(BaseModel):
    run_id: str
    request_id: str
    agent_id: str
    thread_id: str
    state: str
    event_seq: int


class ApprovalDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["approve", "reject"]
    message: str | None = Field(default=None, max_length=4000)


class ApprovalSubmission(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: str = Field(min_length=1, max_length=200)
    approval_id: str = Field(min_length=1, max_length=200)
    decisions: list[ApprovalDecision] = Field(min_length=1, max_length=32)


class HumanAnswer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["respond"]
    message: str = Field(min_length=1, max_length=4000)


class CheckpointDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: str = Field(min_length=1, max_length=200)
    approval_id: str = Field(min_length=1, max_length=200)
    decisions: list[ApprovalDecision | HumanAnswer] = Field(min_length=1, max_length=1)


class CheckpointSeal(BaseModel):
    model_config = ConfigDict(extra="forbid")
    approval_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    checkpoint_id: str = Field(min_length=1, max_length=128)
    operation_id: str = Field(min_length=1, max_length=256)
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    request_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    allowed: list[Literal["approve", "reject", "respond", "edit"]] = Field(
        min_length=1, max_length=4
    )


class RuntimeGrantRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    agent_id: str = Field(min_length=1, max_length=128)
    path: str = Field(min_length=1, max_length=2048)
    method: Literal["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "WEBSOCKET"]


class RuntimeGrantResponse(BaseModel):
    token: str
    origin: str
    expires_at: int


class WorkerConfiguration(BaseModel):
    model_config = ConfigDict(extra="forbid")
    site: str = Field(min_length=1, max_length=48)
    version: str = Field(min_length=1, max_length=128)
    node: str = Field(min_length=1, max_length=48)
    origin: str = Field(min_length=1, max_length=128)
    resources: dict[str, Any]


class WorkerJoin(WorkerConfiguration):
    request_id: str = Field(min_length=16, max_length=128)
    token: str = Field(min_length=32, max_length=256, repr=False)


class WorkerMaterial(BaseModel):
    site: str
    node: str
    public: str
    identity: str
    im_endpoint: str
    public_url: str


class WorkerRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    node: str = Field(min_length=1, max_length=128)
    incarnation: str = Field(min_length=1, max_length=256)
    container_id: str = Field(default="", max_length=128)
    capacity: int | None = Field(default=None, strict=True, ge=1, le=65536)
    sandbox_slots: int | None = Field(default=None, strict=True, ge=1, le=4096)
    tasks_per_sandbox: int | None = Field(default=None, strict=True, ge=1, le=4096)
    sandbox_memory_bytes: int | None = Field(default=None, strict=True, ge=6 * 1024**2, le=1024**5)
    sandbox_nano_cpus: int = Field(default=1_000_000_000, strict=True, ge=10_000_000, lt=2**63)
    sandbox_pids_limit: int = Field(default=128, strict=True, ge=1, lt=2**63)
    guarded_claim: bool = False
    checkpoint_resume: bool = False
    seal: CheckpointSeal | None = None
    run_id: str = Field(default="", max_length=128)
    token: int = Field(default=0, ge=0)
    key: str = Field(default="", max_length=200)
    payload: dict[str, Any] = Field(default_factory=dict)
    state: Literal["unknown", "cancelled", "completed", "failed", "awaiting_approval"] | None = None
    approval_id: str | None = Field(default=None, max_length=200)
    final_frames: list[dict[str, Any]] = Field(default_factory=list)


class MarketObjectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    node: str = Field(min_length=1, max_length=128)
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")


@cache
def shared_catalogs() -> list[tuple[str, APIRouter, list[tuple[re.Pattern[str], set[str]]]]]:
    from octop.api.routers import (
        agents,
        backup,
        experts,
        plugins,
        providers,
        resource_market,
        skill_market,
        skill_packages,
        teams,
    )

    # Each selected endpoint works against shared records or the packaged expert library.
    # Copy its original FastAPI route, including dependencies, methods and response contract.
    groups = [
        (
            "/api/admin",
            backup.router,
            {
                "get_backup_status",
                "get_auto_backup_settings",
                "put_auto_backup_settings",
                "run_auto_backup_now",
            },
        ),
        (
            "/api/admin",
            backup.control_archives,
            {"list_control_archives", "download_control_archive", "delete_control_archive"},
        ),
        ("/api/agents", agents.router, {"list_agents"}),
        ("/api", teams.router, {"list_teams", "team_template_files"}),
        (
            "/api",
            plugins.router,
            {
                "get_plugin_deployment",
                "list_plugins",
                "reload_plugins",
                "install_plugin",
                "upload_plugin",
                "list_market_plugins",
                "install_market_plugin",
                "get_market_plugin_ui_asset",
                "patch_plugin",
                "uninstall_plugin",
            },
        ),
        (
            "/api/providers",
            providers.router,
            {
                "list_provider_presets",
                "list_resolved_models",
                "get_active_model",
                "set_active_model",
                "list_providers",
            },
        ),
        (
            "/api/admin/providers",
            providers.admin_router,
            {
                "admin_list_providers",
                "admin_create_provider",
                "admin_patch_provider",
                "admin_delete_provider",
            },
        ),
        (
            "/api",
            settings.router,
            {"get_upload_settings", "get_captcha_settings", "put_captcha_settings"},
        ),
        (
            "/api",
            resource_market.router,
            {route.name for route in resource_market.router.routes if isinstance(route, APIRoute)},
        ),
        ("/api", skill_packages.router, {"list_skill_packages"}),
        ("/api", skill_market.router, {"catalog", "detail", "icon"}),
        (
            "/api",
            experts.router,
            {
                "list_experts",
                "list_expert_hub",
                "get_expert_hub_item",
                "local_expert_catalog",
                "local_expert_icon",
                "local_expert_detail",
            },
        ),
    ]
    result = []
    for prefix, router, names in groups:
        selected = [r for r in router.routes if isinstance(r, APIRoute) and r.name in names]
        missing = names - {route.name for route in selected}
        if missing:
            raise ValueError(f"Missing Control routes: {sorted(missing)}")
        matches = [
            (
                compile_path(prefix + r.path.replace("{provider_id}", "{provider_id:int}"))[0],
                r.methods or set(),
            )
            for r in selected
        ]
        result.append((prefix, APIRouter(routes=list(selected)), matches))
    return result


def management_path(path: str, method: str = "GET") -> bool:
    path = path.rstrip("/")
    if resource_monitoring_read(path, method):
        return True
    if any(
        method in methods and pattern.fullmatch(path)
        for _, _, matches in shared_catalogs()
        for pattern, methods in matches
    ):
        return True
    return path in {"/api/setup/status", "/api/identity/status", "/api/settings/timezone"} or any(
        path == prefix or path.startswith(prefix + "/")
        for prefix in (
            "/api/auth",
            "/api/users",
            "/api/executions",
            "/api/admin/execution-nodes",
            "/api/admin/expert-assignments",
        )
    )


def build_control_app(server: Any) -> FastAPI:
    app = FastAPI(title=f"{SERVER_NAME} Control", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.mosswork_server = server
    _install_exception_handlers(app)
    for router in (auth.router, auth_ldap.router, auth_oidc.router, auth_oauth.router):
        app.include_router(router, prefix="/api/auth")
    app.include_router(invites.public_router, prefix="/api/auth/invite")
    app.include_router(invites.admin_router, prefix="/api/users/invites")
    app.include_router(user_roles.router, prefix="/api/users/roles")
    app.include_router(users.router, prefix="/api/users")
    app.include_router(expert_assignments.router, prefix="/api/admin/expert-assignments")
    app.include_router(
        build_identity_status_router(canonical_enabled=False, phone_login_available=False),
        prefix="/api/identity",
    )
    app.include_router(executions.router, prefix="/api/executions")
    app.include_router(control_history.router, prefix="/api")
    app.include_router(resource_monitoring_router)
    for prefix, catalog, _ in shared_catalogs():
        app.include_router(catalog, prefix=prefix)
    app.add_api_route("/api/setup/status", setup.status, methods=["GET"])
    app.add_api_route(
        "/api/settings/timezone",
        settings.get_timezone_settings,
        methods=["GET"],
        response_model=settings.TimezoneSettingsResponse,
        summary="Server default timezone",
    )

    @app.post(
        "/api/executions",
        response_model=TaskAccepted,
        status_code=202,
        summary="Submit an employee turn to the durable execution queue",
    )
    async def submit(
        body: TaskSubmission, response: Response, user: Any = Depends(current_user)
    ) -> TaskAccepted:
        run = await submit_text(
            server, user.id, body.agent_id, body.thread_id, body.request_id, body.text
        )
        response.headers["Location"] = f"/api/executions/{run['run_id']}"
        return TaskAccepted(request_id=run["request_key"], **run)

    @app.post(
        "/_cluster/runtime-grant", response_model=RuntimeGrantResponse, include_in_schema=False
    )
    async def runtime_grant(
        body: RuntimeGrantRequest, response: Response, authorization: str = Header(default="")
    ) -> RuntimeGrantResponse:
        scheme, _, bearer = authorization.partition(" ")
        if scheme.lower() != "bearer" or not bearer:
            raise HTTPException(401)
        user = await management_read(server, resolve_user_from_token, server, bearer)
        grant = await issue_runtime_grant(
            server, user=user.id, agent=body.agent_id, path=body.path, method=body.method
        )
        response.headers["Cache-Control"] = "no-store"
        return RuntimeGrantResponse(**grant)

    @app.post("/_cluster/market/object", response_class=Response, include_in_schema=False)
    async def market_object(
        body: MarketObjectRequest, authorization: str = Header(default="")
    ) -> Response:
        if not await management_read(
            server, authorized_worker, server.services.execution_repo, body.node, authorization
        ):
            raise HTTPException(403)
        if body.node not in await management_read(server, server.services.execution_repo.topology):
            raise HTTPException(403)
        try:
            payload = await management_read(
                server,
                read_object,
                server.services.paths.root / "resource-market" / "objects",
                body.digest,
                limit=MAX_BYTES,
            )
        except (OSError, ValueError) as exc:
            raise HTTPException(404) from exc
        return Response(
            payload,
            media_type="application/octet-stream",
            headers={"X-Mosswork-Object-SHA256": body.digest},
        )

    @app.post(
        "/api/executions/{run_id}/approval",
        status_code=202,
        summary="Record an approval or rejection for a pending execution",
    )
    async def approval(
        run_id: str, body: ApprovalSubmission, user: Any = Depends(current_user)
    ) -> dict[str, str]:
        repo = server.services.execution_repo
        run = await management_read(server, repo.get, run_id, user=user.id)
        if run is None:
            raise HTTPException(404)
        await authorize_instance(server, user.id, run["agent_id"])
        await management_read(
            server,
            repo.command,
            run_id,
            user=user.id,
            key=body.request_id,
            kind="approval",
            payload={
                "approval_id": body.approval_id,
                "decisions": [item.model_dump(exclude_none=True) for item in body.decisions],
            },
        )
        return {"run_id": run_id, "request_id": body.request_id}

    @app.get("/api/health", summary="Check the Control process")
    async def health() -> dict[str, Any]:
        return {"ok": True, "role": "control", "started_at": server._started_at}

    @app.post(
        "/api/executions/{run_id}/resume-checkpoint",
        status_code=202,
        summary="Continue a certified restored execution from its saved approval",
    )
    async def resume_checkpoint(
        run_id: str, body: CheckpointDecision, user: Any = Depends(current_user)
    ) -> dict[str, str]:
        await recover_approval(
            server,
            run_id,
            user.id,
            body.request_id,
            {
                "approval_id": body.approval_id,
                "decisions": [item.model_dump(exclude_none=True) for item in body.decisions],
            },
        )
        return {"run_id": run_id, "request_id": body.request_id}

    @app.get("/api/health/ready", summary="Check the management database independently of workers")
    async def ready() -> JSONResponse:
        try:
            ok = (
                server._started
                and await management_read(server, server.services.execution_repo.mode)
                == "distributed-v1"
            )
        except Exception:
            ok = False
        return JSONResponse({"ok": ok, "role": "control"}, status_code=200 if ok else 503)

    samples: dict[str, tuple[str, dict[str, int]]] = {}

    @app.get(
        "/api/admin/execution-nodes",
        summary="List executor generations and their last known leases",
    )
    async def nodes(_: Any = Depends(require_admin())) -> dict[str, Any]:
        rows = await management_read(server, server.services.execution_repo.node_overview)
        attach_samples(rows, samples)
        return {"nodes": rows}

    @app.get(
        "/api/admin/execution-nodes/{node}/review",
        summary="Inspect affected workspaces and unresolved runs",
    )
    async def review(
        node: str, after: str = "", workspace_after: str = "", _: Any = Depends(require_admin())
    ) -> dict[str, Any]:
        return await management_read(
            server,
            server.services.execution_repo.review_node,
            node,
            after,
            workspace_after=workspace_after,
        )

    @app.get(
        "/api/admin/execution-nodes/{node}/review/{run_id}",
        summary="Inspect operation receipts for reconciliation",
    )
    async def review_run(
        node: str, run_id: str, _: Any = Depends(require_admin())
    ) -> dict[str, Any]:
        result = await management_read(
            server, server.services.execution_repo.reconciliation, run_id
        )
        owner = result["run"]["node_id"]
        if owner is None:
            placements = await management_read(
                server, server.services.execution_repo.workspace_inventory, node
            )
            if any(workspace["agent_id"] == result["run"]["agent_id"] for workspace in placements):
                owner = node
        if owner != node:
            raise HTTPException(404)
        return dict(result)

    install_jwt_auth(app, server)

    async def apply_worker(
        body: WorkerConfiguration, response: Response, authorization: str
    ) -> WorkerMaterial:
        response.headers["Cache-Control"] = "no-store"
        try:
            result = await management_read(
                server, enroll, server.services.execution_repo, authorization, **body.model_dump()
            )
        except ExecutionConflict as exc:
            # Never log raw exceptions, node names, credentials or request bodies.
            reason = str(exc).partition(":")[0]
            logger.warning(
                "Worker enrollment denied action=%s reason=%s",
                "join" if isinstance(body, WorkerJoin) else "configure",
                reason if reason in _ENROLLMENT_REASONS else "other",
            )
            denied = HTTPException(403, detail="worker_enrollment_denied")
        except ValueError:
            denied = HTTPException(422, detail="invalid_worker_configuration")
        else:
            return WorkerMaterial(**result)
        # The shared HTTP handler logs chained exceptions, including their raw arguments.
        raise denied

    @app.post("/_cluster/worker/join", include_in_schema=False)
    async def join_worker(
        body: WorkerJoin, response: Response, authorization: str = Header(default="")
    ) -> WorkerMaterial:
        return await apply_worker(body, response, authorization)

    @app.post("/_cluster/worker/configure", include_in_schema=False)
    async def configure_worker(
        body: WorkerConfiguration, response: Response, authorization: str = Header(default="")
    ) -> WorkerMaterial:
        return await apply_worker(body, response, authorization)

    @app.post("/_cluster/worker/{action}", include_in_schema=False)
    async def worker(
        action: Literal[
            "register",
            "heartbeat",
            "drain",
            "claim",
            "begin",
            "checkpoint-seal",
            "check",
            "state",
            "commands",
            "applied",
            "event",
            "transition",
        ],
        body: WorkerRequest,
        authorization: str = Header(default=""),
    ) -> Any:
        if not await management_read(
            server, authorized_worker, server.services.execution_repo, body.node, authorization
        ):
            raise HTTPException(403)
        repo = server.services.execution_repo
        if body.node not in await management_read(server, repo.topology):
            raise HTTPException(403)
        if action == "register":
            if not body.container_id or body.capacity is None or body.sandbox_slots is None:
                raise HTTPException(422)
            await management_read(
                server,
                repo.register,
                body.node,
                body.incarnation,
                "worker",
                container_id=body.container_id,
                capacity=body.capacity,
                sandbox_slots=body.sandbox_slots,
                tasks_per_sandbox=body.tasks_per_sandbox or 1,
                sandbox_memory_bytes=body.sandbox_memory_bytes or 256 * 1024**2,
                sandbox_nano_cpus=body.sandbox_nano_cpus,
                sandbox_pids_limit=body.sandbox_pids_limit,
                dynamic=dynamic_workers(),
            )
        elif action == "heartbeat":
            await management_read(server, repo.heartbeat, body.node, body.incarnation)
            used = body.payload.get("sandbox_usage_bytes")
            sampled = body.payload.get("sandbox_sampled_at")
            if (
                type(used) is int
                and 0 <= used < 2**63
                and type(sampled) is int
                and 0 < sampled < 2**36
            ):
                samples[body.node] = (
                    body.incarnation,
                    {"sandbox_usage_bytes": used, "sandbox_sampled_at": sampled},
                )
        elif action == "drain":
            await management_read(server, repo.drain, body.node, body.incarnation)
        elif action == "claim":
            return await management_read(
                server,
                worker_claim,
                repo,
                body.node,
                body.incarnation,
                body.guarded_claim,
                body.checkpoint_resume,
            )
        elif not body.run_id or not body.token:
            raise HTTPException(422)
        elif action == "begin":
            await management_read(
                server, repo.begin_claim, body.run_id, body.node, body.incarnation, body.token
            )
        elif action == "checkpoint-seal":
            if body.seal is None:
                raise HTTPException(422)
            await management_read(
                server,
                record_pause,
                repo,
                body.run_id,
                body.node,
                body.incarnation,
                body.token,
                body.seal.model_dump(),
            )
        elif action == "commands":
            return await management_read(
                server, repo.commands, body.run_id, body.node, body.incarnation, body.token
            )
        elif action == "applied":
            if not body.key:
                raise HTTPException(422)
            await management_read(
                server, repo.applied, body.run_id, body.node, body.incarnation, body.token, body.key
            )
        elif action == "state":
            try:
                row = await management_read(
                    server, repo.check, body.run_id, body.node, body.incarnation, body.token
                )
            except ExecutionConflict as exc:
                if str(exc) not in {"execution_awaiting_approval", "execution_cancel_requested"}:
                    raise
                return {"state": str(exc).removeprefix("execution_")}
            return {"state": row["state"]}
        elif action == "event":
            if not body.key or body.payload.get("type") != "execution.frames":
                raise HTTPException(422)
            return await management_read(
                server,
                repo.append,
                body.run_id,
                body.node,
                body.incarnation,
                body.token,
                key="worker-event:" + body.key,
                payload=body.payload,
            )
        elif action == "transition":
            if body.state is None or (body.state == "awaiting_approval" and not body.approval_id):
                raise HTTPException(422)
            return await management_read(
                server,
                transition_receipt,
                repo,
                body.run_id,
                body.node,
                body.incarnation,
                body.token,
                body.state,
                approval_id=body.approval_id,
                final_frames=body.final_frames,
                failure=body.payload,
            )
        else:
            await management_read(
                server, repo.check, body.run_id, body.node, body.incarnation, body.token
            )
        return {"ok": True}

    return app
