"""Hide and deny server-side execution for external event accounts."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import PurePosixPath
from typing import Any

from langchain.agents.middleware import AgentMiddleware
from langgraph.config import get_config
from moss_harness.skills.catalog import skill_identity_keys

from octop.infra.agents.middleware.token_quota import configurable_user_id
from octop.infra.backend.isolation import HOST_TOOLS, isolation_enabled
from octop.infra.credits.guards import (
    chat_module_permissions,
    is_event_tool_allowed,
    is_external_event_user,
    needs_event_tool_fallback,
)
from octop.infra.errors import ErrorCode, MossworkError
from octop.infra.gateway.media.inbound_store import chat_attachment_filename
from octop.infra.users.capabilities import TOOL_CAPABILITIES
from octop.infra.utils.asyncio import offload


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
    """Hide and refuse tools an external event account must not run."""

    def __init__(
        self, db: Any, owner: int | None, shared: bool, agent: Callable[[], Any], connectors: Any
    ) -> None:
        super().__init__()
        self._db = db
        self._owner = owner
        self._shared = shared
        self._agent = agent
        self._connectors = connectors

    def _policy(self, user_id: int) -> tuple[bool, bool, set[str]]:
        with self._db.connect() as conn:
            external = is_external_event_user(conn, user_id)
            return (
                external,
                needs_event_tool_fallback(external),
                chat_module_permissions(conn, user_id),
            )

    def _connector_names(self, user_id: int) -> set[str]:
        cfg = get_config().get("configurable") or {}
        selected = (
            self._agent().config.mcp_default_servers
            if cfg.get("mcp_use_default")
            else cfg.get("mcp_servers")
        )
        if not selected:
            return set()
        return set(selected).intersection(self._connectors.list_active_mcp_server_names(user_id))

    @staticmethod
    def _allowed(
        tool: Any, name: str, external: bool, restricted: bool, modules: set[str], servers: set[str]
    ) -> bool:
        metadata = getattr(tool, "metadata", None) or {}
        server = metadata.get("custom_mcp_server") or metadata.get("mcp_server")
        isolated = isolation_enabled()
        if (isolated or restricted) and (name in HOST_TOOLS or metadata.get("mcp_host")):
            return False
        # Web tool handlers call providers directly and do not settle with the wallet.
        if external and name in TOOL_CAPABILITIES:
            return False
        if server:
            return "connectors" in modules and (not (restricted or isolated) or server in servers)
        if name == "search_knowledge":
            return "knowledge_bases" in modules
        return not restricted or name == "read_file" or is_event_tool_allowed(name)

    def _read_allowed(self, request: Any, user_id: int, modules: set[str]) -> bool:
        agent = self._agent()
        path = request.tool_call.get("args", {}).get("file_path")
        if not isinstance(path, str):
            return False
        ws = agent.workspace
        directory = f"inbound/{user_id}" if self._shared else "inbound"
        for root in (directory, ws.tool_path(directory).rstrip("/")):
            filename = chat_attachment_filename(path, root)
            if filename is not None:
                ws.check_subdirectory(directory, filename)
                return True
        if "skill_packages" not in modules:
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

    def _check(self, request: Any) -> None:
        user_id = configurable_user_id() or self._owner
        name = _tool_name(request)
        if user_id is None or not name:
            return
        external, restricted, modules = self._policy(user_id)
        tool = getattr(request, "tool", None)
        servers = (
            self._connector_names(user_id)
            if (restricted or isolation_enabled()) and "connectors" in modules
            else set()
        )
        if self._allowed(tool, name, external, restricted, modules, servers) and (
            not restricted or name != "read_file" or self._read_allowed(request, user_id, modules)
        ):
            return
        raise MossworkError(
            ErrorCode.FORBIDDEN,
            "server tool denied",
            details={"reason": "server_tool_denied", "tools": [name]},
        )

    def _narrow(self, request: Any) -> Any:
        user_id = configurable_user_id() or self._owner
        if user_id is None:
            return request
        external, restricted, modules = self._policy(user_id)
        if "skill_packages" not in modules and request.state.get("skills_metadata"):
            request = request.override(state={**request.state, "skills_metadata": []})
        servers = (
            self._connector_names(user_id)
            if (restricted or isolation_enabled()) and "connectors" in modules
            else set()
        )
        allowed = [
            tool
            for tool in request.tools
            if self._allowed(tool, _catalog_name(tool), external, restricted, modules, servers)
        ]
        return request if len(allowed) == len(request.tools) else request.override(tools=allowed)

    def wrap_model_call(self, request: Any, handler: Any) -> Any:
        return handler(self._narrow(request))

    async def awrap_model_call(self, request: Any, handler: Any) -> Any:
        return await handler(await offload(self._narrow, request))

    def wrap_tool_call(self, request: Any, handler: Any) -> Any:
        self._check(request)
        return handler(request)

    async def awrap_tool_call(self, request: Any, handler: Any) -> Any:
        await offload(self._check, request)
        return await handler(request)
