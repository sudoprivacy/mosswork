"""Resolve the runtime scope of an authenticated transport request."""

from __future__ import annotations

import re
from typing import Any

from octop.infra.bridge.ids import is_bridge_agent_id

_CREATION_PATH = re.compile(
    r"/api/(?:agents|teams|agents/from-expert/[^/]+|experts/(?:market|published|hub)/[^/]+/install)"
)


def creates_agent(method: str, path: str) -> bool:
    return method == "POST" and _CREATION_PATH.fullmatch(path.rstrip("/")) is not None


def runtime_agent(path: str, query: Any) -> str | None:
    if _CREATION_PATH.fullmatch(path.rstrip("/")):
        return None
    match = re.match(r"^/api/(?:plugins/)?agents/([^/]+)(?:/|$)", path)
    if match:
        return None if is_bridge_agent_id(match[1]) else match[1]
    return None


def placement_agent(path: str, query: Any) -> str | None:
    if re.fullmatch(r"/api/agents/[^/]+/(?:private-instance|read)/?", path):
        return None
    if path.startswith(("/api/agents/", "/api/plugins/agents/")):
        return runtime_agent(path, query)
    return None


def grant_agent(method: str, path: str, query: Any) -> str | None:
    if method == "WEBSOCKET" and not re.fullmatch(r"/api/agents/[^/]+/(?:chat|terminal)/ws", path):
        return None
    return placement_agent(path, query)


def private_copy_source(services: Any, user: int, source: str) -> int | None:
    from octop.infra.users.employee_resources import shared_clone_id
    from octop.infra.users.expert_access import ExpertAccess

    access = ExpertAccess(services)
    if access.assigned_only(user) or access.repo.granted(user, source):
        return None
    row = services.agent_repo.get(source)
    if not row or not row.enabled or not row.is_shared or row.kind == "team" or row.user_id == user:
        return None
    if services.agent_repo.get(shared_clone_id(source, user)) is not None:
        return None
    return int(row.user_id) if row.user_id is not None else None


async def runtime_owner(
    server: Any, path: str, user: Any, query: Any, *, headers: Any = None
) -> int | None:
    if path.startswith("/api/company-runtime/"):
        from octop.infra.company_runtime.service import authenticate_company_device

        headers = headers or {}
        identity = await server.management_io.run(
            authenticate_company_device,
            server.services,
            headers.get("x-mosswork-device-credential", ""),
            headers.get("origin"),
        )
        return int(identity["owner_user_id"])
    owner = user.id if user is not None else None
    agent_id = runtime_agent(path, query)
    if agent_id and placement_agent(path, query) and user is not None:
        from octop.api.common.agent import assert_agent_access_row

        row = await server.management_io.run(server.services.agent_repo.get, agent_id)
        if row is not None:
            if row.user_id != user.id:
                assert_agent_access_row(row, user)
            owner = row.user_id
    if not re.match(r"^/api/(?:plugins/)?agents/", path) and path.startswith(
        (
            "/api/admin/",
            "/api/providers",
            "/api/plugins",
            "/api/skill-packages",
            "/api/market",
            "/api/experts",
            "/api/settings",
        )
    ):
        owner = None
    return owner
