"""Authorize Web chat tools for the acting user and the running workspace."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import ToolMessage
from langgraph.config import get_config
from moss_harness.skills.catalog import skill_identity_keys

from octop.infra.agents.middleware.token_quota import configurable_user_id
from octop.infra.credits.guards import (
    WORKSPACE_TOOLS,
    chat_tool_permissions,
    is_event_tool_allowed,
    is_external_event_user,
    plugin_is_open,
)
from octop.infra.credits.runtime_billing import paid_company_call
from octop.infra.db.repos._base import now_ts
from octop.infra.devices.protocol import FILE_TOOLS as DEVICE_FILE_TOOLS
from octop.infra.errors import ErrorCode, MossworkError
from octop.infra.gateway.media.inbound_store import chat_attachment_filename
from octop.infra.utils.asyncio import offload

# These builtins have the same per-operation price as their company runtime counterparts.
_PAID_TOOLS = {
    "tavily_search": "web_search",
    "brave_search": "web_search",
    "kimi_search": "web_search",
    "google_search": "web_search",
    "searchfree_search": "web_search",
    "generate_image": "image",
    "generate_video": "video",
}
_MODULE_TOOLS = {"credential_http": "credentials", "search_knowledge": "knowledge_bases"}


@dataclass
class _ToolAccess:
    admin: bool
    personal: bool
    shared: bool
    user_id: int
    modules: set[str]
    servers: set[str]
    paid_plugins: set[str]


class _ToolFailure(Exception):
    def __init__(self, result: ToolMessage):
        self.result = result


def _catalog_name(tool: Any) -> str:
    if isinstance(tool, dict):
        function = tool.get("function")
        raw = tool.get("name")
        if raw is None and isinstance(function, dict):
            raw = function.get("name")
        return str(raw or "")
    return str(getattr(tool, "name", "") or "")


def _tool_name(request: Any) -> str:
    call = getattr(request, "tool_call", None)
    if isinstance(call, dict):
        return str(call.get("name") or "")
    return str(getattr(call, "name", "") or "")


class ExternalEventToolMiddleware(AgentMiddleware[Any, Any]):
    """Apply the current caller's permissions before discovery and execution."""

    def __init__(
        self,
        db: Any,
        row: Callable[[], Any],
        agent: Callable[[], Any],
        connectors: Any,
        *,
        isolated_workspace: bool = False,
    ) -> None:
        super().__init__()
        self._db = db
        self._row = row
        self._agent = agent
        self._connectors = connectors
        self._isolated_workspace = isolated_workspace

    def _policy(self, names: set[str]) -> _ToolAccess | None:
        row = self._row()
        if row is None or not row.enabled:
            return None
        shared = bool(row.is_shared)
        user_id = configurable_user_id()
        if user_id is None and not shared:
            user_id = row.user_id
        if user_id is None or (not shared and user_id != row.user_id):
            return None
        with self._db.connect() as conn:
            admin, modules = chat_tool_permissions(conn, user_id)
            plugins = {_PAID_TOOLS[name] for name in names if name in _PAID_TOOLS}
            if plugins and is_external_event_user(conn, user_id):
                plugins = {p for p in plugins if plugin_is_open(conn, p, now_ts())}
        return _ToolAccess(
            admin,
            not shared and user_id == row.user_id,
            shared,
            user_id,
            modules,
            self._connector_names(user_id) if "connectors" in modules else set(),
            plugins,
        )

    def _connector_names(self, user_id: int) -> set[str]:
        try:
            cfg = get_config().get("configurable") or {}
        except RuntimeError:
            return set()
        selected = (
            self._agent().config.mcp_default_servers
            if cfg.get("mcp_use_default")
            else cfg.get("mcp_servers")
        )
        if not selected:
            return set()
        return set(selected).intersection(self._connectors.list_active_mcp_server_names(user_id))

    def _workspace_denial(self, access: _ToolAccess) -> str | None:
        if "terminal" not in access.modules:
            return "permission"
        if not access.personal:
            return "workspace_scope"
        if not access.admin and not self._isolated_workspace:
            return "sandbox_unavailable"
        return None

    def _denial(self, tool: Any, name: str, access: _ToolAccess) -> str | None:
        metadata = getattr(tool, "metadata", None) or {}
        server = metadata.get("custom_mcp_server") or metadata.get("mcp_server")
        if server:
            if metadata.get("mcp_host") and (not access.admin or self._isolated_workspace):
                return "permission"
            return None if server in access.servers else "permission"
        if name == "read_file":
            # An upload or selected skill manifest can also be read without a shell grant.
            return None
        if name in WORKSPACE_TOOLS or name == "send_file_to_user":
            return self._workspace_denial(access)
        plugin = _PAID_TOOLS.get(name)
        if plugin:
            if plugin not in access.paid_plugins:
                return "permission"
            if plugin in {"image", "video"}:
                return self._workspace_denial(access)
            return None
        if name in {"memory_search", "memory_get"}:
            return None if access.personal else "workspace_scope"
        if name == "tool_search" or name in DEVICE_FILE_TOOLS or is_event_tool_allowed(name):
            return None
        module = _MODULE_TOOLS.get(name)
        if name.startswith("cronjob_"):
            module = "tasks"
        elif name.startswith("mobile_"):
            module = "mobile"
        elif name == "web_fetch":
            module = "browser"
        if module:
            return None if module in access.modules else "permission"
        # Unclassified tools (e.g. host shell and arbitrary host plugins) have no
        # employee execution grant. Delegated agents must not bypass these checks.
        return None if access.admin else "permission"

    def _read_allowed(self, request: Any, access: _ToolAccess) -> bool:
        agent = self._agent()
        path = request.tool_call.get("args", {}).get("file_path")
        if not isinstance(path, str):
            return False
        ws = agent.workspace
        directory = f"inbound/{access.user_id}" if access.shared else "inbound"
        for root in (directory, ws.tool_path(directory).rstrip("/")):
            filename = chat_attachment_filename(path, root)
            if filename is not None:
                try:
                    ws.check_subdirectory(directory, filename)
                except PermissionError:
                    return False
                return True
        if "skill_packages" not in access.modules:
            return False
        manifest = PurePosixPath(path)
        if manifest.name != "SKILL.md" or ".." in manifest.parts:
            return False
        roots = ws.skill_paths(extra=agent.config.skills_dir)
        if manifest.parent.parent not in {PurePosixPath(root) for root in roots}:
            return False
        selected = (get_config().get("configurable") or {}).get("skills")
        assigned = getattr(agent, "_mosswork_allowed_skills", None)
        for item in request.state.get("skills_metadata") or ():
            if item.get("path") == path:
                keys = skill_identity_keys(item)
                return (
                    not keys.intersection(agent.config.skills_disabled or ())
                    and (selected is None or bool(keys.intersection(selected)))
                    and (assigned is None or manifest.parent.name in assigned)
                )
        return False

    def _check(self, request: Any) -> int:
        name = _tool_name(request)
        cause: str | None = "workspace_scope"
        access = self._policy({name})
        if access is not None:
            cause = self._denial(getattr(request, "tool", None), name, access)
            if cause is None and name == "read_file":
                cause = self._workspace_denial(access)
                if cause and self._read_allowed(request, access):
                    cause = None
            if cause is None:
                return access.user_id
        raise MossworkError(
            ErrorCode.FORBIDDEN,
            "server tool denied",
            details={"reason": "server_tool_denied", "tools": [name], "cause": cause},
        )

    def _narrow(self, request: Any) -> Any:
        access = self._policy({_catalog_name(tool) for tool in request.tools})
        if access is None:
            return request.override(tools=[], state={**request.state, "skills_metadata": []})
        if "skill_packages" not in access.modules and request.state.get("skills_metadata"):
            request = request.override(state={**request.state, "skills_metadata": []})
        allowed = [
            tool
            for tool in request.tools
            if self._denial(tool, _catalog_name(tool), access) is None
        ]
        return request if len(allowed) == len(request.tools) else request.override(tools=allowed)

    def wrap_model_call(self, request: Any, handler: Any) -> Any:
        return handler(self._narrow(request))

    async def awrap_model_call(self, request: Any, handler: Any) -> Any:
        return await handler(await offload(self._narrow, request))

    async def _paid(self, user_id: int, request: Any, handler: Any) -> ToolMessage:
        name = _tool_name(request)
        config = get_config().get("configurable") or {}
        task = f"web/{config.get('agent_id', '')}/{config.get('thread_id', '')}"
        call = request.tool_call

        async def invoke() -> dict[str, Any]:
            result = await handler(request)
            if result.status == "error" or (
                isinstance(result.content, str) and result.content.startswith("Error:")
            ):
                raise _ToolFailure(result)
            return result.model_dump(mode="json")

        try:
            record = await paid_company_call(
                self._db,
                user_id,
                task,
                name,
                _PAID_TOOLS[name],
                {"operation_id": call["id"], "args": call.get("args", {})},
                invoke,
            )
        except _ToolFailure as exc:
            return exc.result
        return ToolMessage.model_validate(record)

    def wrap_tool_call(self, request: Any, handler: Any) -> Any:
        user_id = self._check(request)
        if _tool_name(request) in _PAID_TOOLS:

            async def invoke(req: Any) -> Any:
                return handler(req)

            return asyncio.run(self._paid(user_id, request, invoke))
        return handler(request)

    async def awrap_tool_call(self, request: Any, handler: Any) -> Any:
        user_id = await offload(self._check, request)
        if _tool_name(request) in _PAID_TOOLS:
            return await self._paid(user_id, request, handler)
        return await handler(request)
