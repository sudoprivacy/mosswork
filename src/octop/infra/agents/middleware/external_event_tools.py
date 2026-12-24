"""Authorize Web chat tools for the acting user and the running workspace."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import ToolMessage
from langgraph.config import get_config
from langgraph.types import Command
from moss_harness.skills.catalog import skill_identity_keys

from octop.infra.agents.middleware.token_quota import configurable_user_id
from octop.infra.credits.guards import (
    WORKSPACE_TOOLS,
    chat_tool_permissions,
    is_event_tool_allowed,
)
from octop.infra.credits.runtime_billing import paid_company_call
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
    "parallel_search_web_search": "web_search",
    "searchfree_search": "web_search",
    "generate_image": "image",
    "generate_video": "video",
}
_MODULE_TOOLS = {"credential_http": "credentials"}


@dataclass
class _ToolAccess:
    admin: bool
    personal: bool
    shared: bool
    user_id: int
    modules: set[str]
    servers: set[str]


class _ToolFailure(Exception):
    def __init__(self, result: ToolMessage | Command[Any]):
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
        plugin_tools: frozenset[str] = frozenset(),
    ) -> None:
        super().__init__()
        self._db = db
        self._row = row
        self._agent = agent
        self._connectors = connectors
        self._isolated_workspace = isolated_workspace
        self._plugin_tools = plugin_tools

    def _policy(self) -> _ToolAccess | None:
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
        return _ToolAccess(
            admin,
            not shared and user_id == row.user_id,
            shared,
            user_id,
            modules,
            self._connector_names(user_id),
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

    def _shell_denial(self, access: _ToolAccess) -> str | None:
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
        if name == "execute":
            return self._shell_denial(access)
        if name in WORKSPACE_TOOLS or name == "send_file_to_user":
            return None if access.personal else "workspace_scope"
        if name in {
            "browser_use",
            "web_fetch",
            "search_knowledge",
            "agent_list",
            "ask_agent",
            "task",
        }:
            return None
        plugin = _PAID_TOOLS.get(name)
        if plugin:
            if plugin in {"image", "video"}:
                return None if access.personal else "workspace_scope"
            return None
        if name in {"memory_search", "memory_get"}:
            return None if access.personal else "workspace_scope"
        if name == "tool_search" or name in DEVICE_FILE_TOOLS or is_event_tool_allowed(name):
            return None
        if name in self._plugin_tools:
            if name in self._agent().config.tools_disabled:
                return "permission"
            return None if access.personal else "workspace_scope"
        module = _MODULE_TOOLS.get(name)
        if name.startswith("cronjob_"):
            module = "tasks"
        elif name.startswith("mobile_"):
            module = "mobile"
        if module:
            return None if module in access.modules else "permission"
        # Reserved host operations have no implicit employee execution grant.
        return None if access.admin else "permission"

    def _read_allowed(self, request: Any, access: _ToolAccess) -> bool:
        agent = self._agent()
        path = request.tool_call.get("args", {}).get("file_path")
        if not isinstance(path, str):
            return False
        ws = agent.workspace
        inbound_directory = f"inbound/{access.user_id}" if access.shared else "inbound"
        for root in (inbound_directory, ws.tool_path(inbound_directory).rstrip("/")):
            filename = chat_attachment_filename(path, root)
            if filename is not None:
                try:
                    ws.check_subdirectory(inbound_directory, filename)
                except PermissionError:
                    return False
                return True
        target = PurePosixPath(path)
        if ".." in target.parts or not request.state.get("skills_metadata"):
            return False
        roots = ws.skill_paths(extra=agent.config.skills_dir)
        trusted_roots = {PurePosixPath(root) for root in roots}
        selected = (get_config().get("configurable") or {}).get("skills")
        assigned = getattr(agent, "_mosswork_allowed_skills", None)
        for item in request.state.get("skills_metadata") or ():
            manifest = PurePosixPath(item["path"])
            directory = manifest.parent
            if (
                manifest.name != "SKILL.md"
                or directory.parent not in trusted_roots
                or not target.is_relative_to(directory)
            ):
                continue
            keys = skill_identity_keys(item)
            if keys.intersection(agent.config.skills_disabled or ()):
                return False
            if selected is not None and not keys.intersection(selected):
                return False
            if assigned is not None and directory.name not in assigned:
                return False
            if target != manifest:
                # Also verify the physical target before reading an external package asset.
                root = Path(ws.resolve_path(str(directory)))
                leaf = Path(ws.resolve_path(path))
                if not leaf.resolve().is_relative_to(root.resolve()):
                    return False
            return True
        return False

    def _check(self, request: Any) -> int:
        name = _tool_name(request)
        cause: str | None = "workspace_scope"
        access = self._policy()
        if access is not None:
            cause = self._denial(getattr(request, "tool", None), name, access)
            if cause is None and (
                name in WORKSPACE_TOOLS - {"execute"} or name == "send_file_to_user"
            ):
                args = request.tool_call.get("args", {})
                path = args.get("file_path") or args.get("path") or "."
                if access.personal:
                    workspace = self._agent().workspace
                    try:
                        workspace.check_subdirectory(".", workspace.resolve_path(path))
                    except (PermissionError, ValueError):
                        cause = "workspace_scope"
                else:
                    cause = "workspace_scope"
                if cause and name == "read_file" and self._read_allowed(request, access):
                    cause = None
            if cause is None:
                return access.user_id
        raise MossworkError(
            ErrorCode.FORBIDDEN,
            "server tool denied",
            details={"reason": "server_tool_denied", "tools": [name], "cause": cause},
        )

    def _narrow(self, request: Any) -> Any:
        access = self._policy()
        if access is None:
            return request.override(tools=[], state={**request.state, "skills_metadata": []})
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

    async def _paid(self, user_id: int, request: Any, handler: Any) -> ToolMessage | Command[Any]:
        name = _tool_name(request)
        config = get_config().get("configurable") or {}
        task = f"web/{config.get('agent_id', '')}/{config.get('thread_id', '')}"
        call = request.tool_call
        args = call.get("args", {})
        body = {"operation_id": call["id"], "args": args}
        if name == "generate_video" and "duration" in args:
            body["duration"] = args["duration"]

        async def invoke() -> dict[str, Any]:
            result: ToolMessage | Command[Any] = await handler(request)
            # Deferred tools activate their schema with a Command before execution.
            # Preserve the graph update and release the reservation for this attempt.
            if (
                isinstance(result, Command)
                or result.status == "error"
                or (isinstance(result.content, str) and result.content.startswith("Error:"))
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
                body,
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
