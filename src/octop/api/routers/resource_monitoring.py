"""Authorized capacity and fixed telemetry queries, plus the internal scrape endpoint."""

import hmac
import os
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from prometheus_client import CONTENT_TYPE_LATEST

from octop.api.common.reads import management_read
from octop.api.deps import get_server, require_permission
from octop.infra.backend.isolation import isolation_enabled
from octop.infra.execution.capacity import CapacitySnapshot, capacity_snapshot
from octop.infra.execution.resource_metrics import running_sandboxes, sandbox_metrics
from octop.infra.execution.resource_series import ResourceSeries, Window, resource_series
from octop.infra.users.identity import User
from octop.infra.users.permissions import MONITORING_VIEW

CAPACITY_PATH = "/api/monitoring/capacity"
SERIES_PATH = "/api/monitoring/timeseries"
SCRAPE_PATH = "/_cluster/resource-metrics"
router = APIRouter()
scrape_router = APIRouter()
viewer = Depends(require_permission(MONITORING_VIEW))


def resource_monitoring_read(path: str, method: str) -> bool:
    return method == "GET" and path.rstrip("/") in {CAPACITY_PATH, SERIES_PATH}


@router.get(
    CAPACITY_PATH,
    summary="Read the shared sandbox budget and Worker capacity",
    description=(
        "The site limit counts shared memory once and assumes optimal placement on ready "
        "Workers. Only administrators receive the experts occupying each Worker's slots."
    ),
)
async def capacity(
    response: Response, user: User = viewer, server: Any = Depends(get_server)
) -> CapacitySnapshot:
    response.headers["Cache-Control"] = "no-store"
    return await management_read(
        server, capacity_snapshot, server.services.execution_repo, include_experts=user.is_admin
    )


@router.get(SERIES_PATH, summary="Read resource metrics and trends for a Worker")
async def timeseries(
    request: Request,
    response: Response,
    node_id: str = Query("local", min_length=1, max_length=128),
    window: Window = "1h",
    _: Any = viewer,
    server: Any = Depends(get_server),
) -> ResourceSeries:
    response.headers["Cache-Control"] = "no-store"
    snapshot = await management_read(server, capacity_snapshot, server.services.execution_repo)
    if (node_id != "local" or snapshot.tracking_state != "untracked") and not any(
        node.node_id == node_id for node in snapshot.nodes
    ):
        raise HTTPException(404)
    monitoring = server.services.config.monitoring
    origin = monitoring.prometheus_url
    if (
        not origin
        and snapshot.tracking_state == "untracked"
        and getattr(server, "role", None) == "monolith"
        and os.environ.get("MOSSWORK_DESKTOP", "").strip().lower() in {"1", "true", "yes", "on"}
        and not isolation_enabled()
    ):
        return await management_read(
            server,
            request.app.state.local_resource_monitor.read,
            server.services.paths.root,
            window,
        )
    return await resource_series(
        origin,
        node_id,
        window,
        monitoring.mountpoint,
    )


def _metrics(server: Any, path: str, authorization: str) -> bytes:
    if not path:
        raise HTTPException(404)
    try:
        token = Path(path).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        raise HTTPException(503) from None
    if not token or not hmac.compare_digest(authorization.encode(), f"Bearer {token}".encode()):
        raise HTTPException(401)

    runtime = server.app_runtime
    if runtime is None:
        raise HTTPException(503)
    worker = server.execution if server.role == "worker" else None
    node = worker.node if worker else None
    harness = runtime.agent_registry.harness_manager
    return sandbox_metrics(
        node or "local",
        loaded=len(harness.list_agents()) if harness else None,
        running=server.services.execution_repo.running_task_count(node) if node else None,
        containers=running_sandboxes(node) if isolation_enabled() else None,
    )


@scrape_router.get(SCRAPE_PATH, include_in_schema=False)
async def scrape(request: Request, server: Any = Depends(get_server)) -> Response:
    content = await management_read(
        server,
        _metrics,
        server,
        server.config.monitoring.scrape_token_file,
        request.headers.get("authorization", ""),
    )
    return Response(
        content, headers={"Content-Type": CONTENT_TYPE_LATEST, "Cache-Control": "no-store"}
    )
