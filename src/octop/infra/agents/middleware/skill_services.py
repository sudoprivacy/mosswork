"""Supply scoped SDK endpoints during the existing execute tool call and its approval flow."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from pathlib import Path, PurePosixPath
from typing import Any

from deepagents.middleware._utils import append_to_system_message
from langchain.agents.middleware import AgentMiddleware
from moss_harness.runtime_env import command_service_env as shell_command_env

from octop.infra.agents.middleware.token_quota import configurable_user_id
from octop.infra.credentials.broker import CredentialBroker, ScriptGrant
from octop.infra.credentials.script_services import SERVICE_FILE, script_invocation
from octop.infra.credentials.script_transport import CallService, script_endpoints
from octop.infra.errors import ErrorCode, MossworkError
from octop.infra.skills.documents import execution_skill_sources
from octop.infra.utils.execution_context import command_service_env
from octop.infra.utils.frontmatter import parse_frontmatter

Prepare = Callable[[str, str], Awaitable[tuple[list[ScriptGrant], CallService] | None]]


class SkillServicesMiddleware(AgentMiddleware[Any, Any]):
    def __init__(
        self,
        prepare: Prepare,
        roots: list[str],
        *,
        container: Callable[[], Any] | None = None,
        command_env: ContextVar[dict[str, str] | None] = command_service_env,
    ):
        self.prepare = prepare
        self.container = container
        self.command_env = command_env
        self.hint = (
            "For an installed skill with mosswork-services.json, use execute to invoke its original "
            "Python or Node script directly by its quoted absolute path in one command. The runtime "
            "supplies its bound service environment for that invocation. Installed skill roots: "
            + ", ".join(dict.fromkeys(roots))
        )

    async def awrap_model_call(self, request: Any, handler: Any) -> Any:
        return await handler(
            request.override(
                system_message=append_to_system_message(request.system_message, self.hint)
            )
        )

    async def awrap_tool_call(self, request: Any, handler: Any) -> Any:
        tool = request.tool_call
        invocation = (
            script_invocation(tool["args"].get("command", ""))
            if tool["name"] == "execute"
            else None
        )
        prepared = await self.prepare(*invocation) if invocation else None
        if not prepared or not prepared[0]:
            return await handler(request)
        grants, call = prepared
        if (
            invocation
            and invocation[0] == "shareone"
            and invocation[1].endswith("/scripts/shareone_api_request.js")
        ):
            # A leading slash makes virtual shells translate the API route into a file path.
            args = tool["args"]
            command = args["command"].replace(" /api/v1/", " api/v1/", 1)
            request = request.override(tool_call={**tool, "args": {**args, "command": command}})
        async with script_endpoints(
            [g.service for g in grants],
            call,
            container=self.container() if self.container else None,
        ) as env:
            token = self.command_env.set(env)
            try:
                return await handler(request)
            finally:
                self.command_env.reset(token)


def isolated_skill_services(
    broker: CredentialBroker,
    agent_id: str,
    workspace: Any,
    extra: list[str],
    *,
    docker: bool = True,
    packages_root: Path | None = None,
) -> SkillServicesMiddleware:
    sources = execution_skill_sources(workspace, extra, None if docker else packages_root)

    def container_path(source: Any, path: str) -> Path | PurePosixPath:
        resolved = source.resolve_path(path)
        if docker:
            return PurePosixPath(workspace.backend._map_path(resolved))
        return Path(resolved)

    async def prepare(slug: str, script: str) -> tuple[list[ScriptGrant], CallService] | None:
        user = configurable_user_id()
        script_path = PurePosixPath(script) if docker else Path(script)
        if user is None or not script_path.is_absolute():
            return None
        for source, root in sources:
            directory = f"{root.rstrip('/')}/{slug}"
            manifest = await source.aread_text(directory + "/SKILL.md")
            if manifest is None or parse_frontmatter(manifest)[0].get("removed"):
                continue
            location = container_path(source, directory)
            if not script_path.is_relative_to(location):
                return None
            if await source.aread_text(f"{directory}/{SERVICE_FILE}") is None:
                return None
            break
        else:
            return None
        grants = await broker.script_grants(agent_id, user, slug)
        if not grants:
            raise MossworkError.localized(ErrorCode.CREDENTIAL_BINDING_INVALID)
        by_alias = {g.service.id: g for g in grants}

        async def call(request: dict[str, Any]) -> dict[str, Any]:
            grant = by_alias[request["alias"]]
            reply = await broker.script_call(
                agent_id,
                user,
                slug,
                grant,
                method=request["method"],
                path=request["path"],
                query=request.get("query"),
                body=request.get("body"),
                transfer=request.get("transfer"),
                public=request.get("public", False),
                idempotency_key=request.get("idempotency_key"),
            )
            return reply.model_dump()

        return grants, call

    return SkillServicesMiddleware(
        prepare,
        [str(container_path(source, root)) for source, root in sources],
        container=(lambda: workspace.backend._container) if docker else None,
        command_env=command_service_env if docker else shell_command_env,
    )
