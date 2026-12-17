"""Request a credential in a separate checkpoint before dispatching any tool calls."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from typing import Annotated, Any, NotRequired

from langchain.agents.middleware import AgentMiddleware
from langchain.agents.middleware.types import AgentState, PrivateStateAttr, hook_config
from langchain_core.messages import HumanMessage, ToolMessage
from langgraph.config import get_config
from langgraph.types import interrupt
from moss_harness.skills.catalog import skill_identity_keys, skill_slug_from_path

from octop.infra.agents.middleware.token_quota import configurable_user_id
from octop.infra.connectors.dialog import connect_tool, missing_fields
from octop.infra.connectors.private_output import load_custom_tools
from octop.infra.credentials.dialog import CredentialDialog, credential_scope, valid_scope
from octop.infra.credentials.execution import SkillCall, cron_authorization, skill_call
from octop.infra.credentials.requirements import parse_credential_requirements
from octop.infra.credentials.script_services import script_invocation
from octop.infra.errors import ErrorCode, MossworkError
from octop.infra.utils.asyncio import offload
from octop.infra.utils.execution_context import execution_run_id

ACTION = "mosswork_credential_request"


def task_scope(messages: list[Any], thread: str) -> str:
    run = execution_run_id.get()
    if run:
        return "run:" + run
    human = next((m for m in reversed(messages) if isinstance(m, HumanMessage)), None)
    if human is None or not human.id or not thread:
        return ""
    return hashlib.sha256(f"{thread}\0{human.id}".encode()).hexdigest()


async def pending_credential_pause(
    dialog: CredentialDialog, registry: Any, user: int, agent: str, thread: str
) -> dict[str, Any] | None:
    rows = await offload(dialog.repo.waiting_on_thread, user, agent, thread)
    if not rows:
        return None
    graph = (await registry.ensure_runtime(agent)).graph
    snapshot = await graph.aget_state({"configurable": {"thread_id": thread}})
    for task in snapshot.tasks:
        if task.name != "CredentialDialogMiddleware.after_model" or len(task.interrupts) != 1:
            continue
        request = task.interrupts[0].value
        actions = request.get("action_requests", []) if isinstance(request, dict) else []
        if len(actions) != 1 or actions[0].get("name") != ACTION:
            continue
        request_id = actions[0].get("args", {}).get("request_id")
        for row in rows:
            if row["request_id"] == request_id:
                return dict(request)
    return None


class CredentialTurnState(AgentState[Any]):
    credential_turn: NotRequired[Annotated[dict[str, Any], PrivateStateAttr]]
    credential_call_skills: NotRequired[Annotated[dict[str, str], PrivateStateAttr]]


class CredentialDialogMiddleware(AgentMiddleware[Any, Any]):
    state_schema = CredentialTurnState

    async def abefore_agent(self, state: Any, runtime: Any) -> dict[str, Any]:
        cfg = get_config().get("configurable") or {}
        # Persist only the identity and tool selection used by the current chat turn.
        # The request object can also contain live integrations and private plugin config.
        context = {
            key: cfg[key]
            for key in (
                "user",
                "thread_id",
                "source",
                "model",
                "skills",
                "conversation_mode",
                "mcp_servers",
                "mcp_use_default",
            )
            if key in cfg
        }
        named = cfg.get("credential_dispatch")
        allowed = cfg.get("skills")
        if (
            isinstance(named, str)
            and named
            and cron_authorization.get() is None
            and (allowed is None or named in allowed)
        ):
            meta = await self.dialog.skill_metadata(self.agent_id, named)
            if meta is not None:
                context["credential_dispatch"] = named
                context["dispatch_scope"] = task_scope(
                    state.get("messages", []), str(cfg.get("thread_id") or "")
                )
        return {
            "credential_turn": {**context, "agent_id": self.agent_id},
            "credential_call_skills": {},
        }

    def __init__(
        self,
        dialog: CredentialDialog,
        agent_id: str,
        load_tools: Any = None,
        default_servers: Callable[[], list[str] | None] | None = None,
    ):
        self.default_servers = default_servers
        self.load_tools = load_tools
        self.dialog = dialog
        self.agent_id = agent_id

    async def _connections(self) -> dict[str, Any]:
        cfg = get_config().get("configurable") or {}
        selected = (
            self.default_servers()
            if cfg.get("mcp_use_default") and self.default_servers
            else cfg.get("mcp_servers")
        )
        user = configurable_user_id()
        connector = self.dialog.connectors
        if not selected or user is None or not connector:
            return {}
        resolved = await offload(connector.connectors.resolve_server_names, user, selected)
        return {name: item for name, item in resolved.items() if item.get("kind") == "custom-mcp"}

    async def _authorized_tools(self, connections: dict[str, Any], scope: str) -> list[Any]:
        connector = self.dialog.connectors
        user = configurable_user_id()
        if not connector or user is None:
            return []
        tools = []
        for name, item in connections.items():
            spec = await offload(connector.resolve, user, self.agent_id, scope, name)
            if spec is None:
                tools.append(connect_tool(name))
            elif self.load_tools and not missing_fields(item["spec"]):
                tools.extend(await self.load_tools(user, name, spec))
            else:
                tools.extend(await load_custom_tools(name, spec))
        return tools

    async def awrap_model_call(self, request: Any, handler: Any) -> Any:
        def server_name(tool: Any) -> str | None:
            name = (getattr(tool, "metadata", None) or {}).get("custom_mcp_server")
            return name if isinstance(name, str) else None

        mounted = {server_name(t) for t in request.tools if server_name(t)}
        if mounted:
            selected = {k: v for k, v in (await self._connections()).items() if k in mounted}
            thread = str((get_config().get("configurable") or {}).get("thread_id") or "")
            tools = await self._authorized_tools(
                selected, task_scope(request.state.get("messages", []), thread)
            )
            other = [t for t in request.tools if not server_name(t)]
            reserved = {getattr(t, "name", None) for t in other}
            request = request.override(tools=other + [t for t in tools if t.name not in reserved])
        return await handler(request)

    def _dispatch(self, state: Any, user: int, thread: str, scope: str) -> str | None:
        turn = state.get("credential_turn") or {}
        if (
            scope
            and turn.get("dispatch_scope") == scope
            and turn.get("thread_id") == thread
            and str(turn.get("user")) == str(user)
            and turn.get("agent_id") == self.agent_id
        ):
            return turn.get("credential_dispatch")
        return None

    async def _legacy_skill(self, state: Any, user: int, scope: str, alias: str) -> str | None:
        # Older SKILL.md files may supply only the declared requirement ID.
        selected = (get_config().get("configurable") or {}).get("skills")
        catalog = state.get("skills_metadata") or []
        if catalog:
            slugs = {
                item.get("slug") or skill_slug_from_path(item.get("path")) or item.get("name")
                for item in catalog
                if selected is None or skill_identity_keys(item).intersection(selected)
            }
        else:
            slugs = set(selected or [])
        if len(slugs) != 1:
            return None
        slug = slugs.pop()
        if not isinstance(slug, str):
            return None
        meta = await self.dialog.skill_metadata(self.agent_id, slug)
        if not any(req.id == alias for req in parse_credential_requirements(meta)):
            return None
        bindings = await offload(
            self.dialog.services.credential_binding_repo.find_active_by_alias, alias, self.agent_id
        )
        if any(
            b.user_id == user
            and valid_scope(b, scope)
            and (b.consumer_type, b.consumer_id, b.requirement_id) != ("agent_skill", slug, alias)
            for b in bindings
        ):
            return None
        return slug

    @hook_config(can_jump_to=["end"])
    async def aafter_model(self, state: Any, runtime: Any) -> dict[str, Any] | None:
        messages = state["messages"]
        calls = getattr(messages[-1], "tool_calls", []) if messages else []
        user = configurable_user_id()
        thread = str((get_config().get("configurable") or {}).get("thread_id") or "")
        scope = task_scope(messages, thread)
        if not calls or user is None or not scope or not thread:
            return None
        if cron_authorization.get() is not None:
            return None
        dispatched = self._dispatch(state, user, thread, scope)
        inferred: dict[str, str] = {}
        for call in calls:
            if not call.get("id"):
                continue
            args = call["args"]
            if call["name"] == "credential_http":
                alias = args.get("binding_alias")
                if not isinstance(alias, str):
                    continue
                slug = args.get("skill")
                if dispatched:
                    if slug and slug != dispatched:
                        continue
                    slug = dispatched
                    inferred[call["id"]] = slug
                if not slug:
                    slug = await self._legacy_skill(state, user, scope, alias)
                    if slug:
                        inferred[call["id"]] = slug
                if not isinstance(slug, str) or ":" in slug:
                    continue
                requirements = [alias]
            elif call["name"].endswith("_authorize_connection"):
                name = call["name"].removesuffix("_authorize_connection")
                item = (await self._connections()).get(name)
                if not item or not missing_fields(item["spec"]):
                    continue
                slug = "mcp:" + name
                requirements = ["connection"]
            elif call["name"] == "execute" and (
                invocation := script_invocation(args.get("command", ""))
            ):
                slug = invocation[0]
                meta = await self.dialog.skill_metadata(self.agent_id, slug)
                requirements = [r.id for r in parse_credential_requirements(meta) if r.service]
            else:
                continue
            for requirement in requirements:
                if not isinstance(requirement, str) or not isinstance(slug, str):
                    continue
                row = await self.dialog.prepare(
                    (user, self.agent_id, thread, scope, call["id"], slug, requirement),
                    confirm_call=call["name"] == "credential_http" and not dispatched,
                )
                if row is None:
                    continue
                request_id = row["request_id"]
                result = interrupt(
                    {
                        "action_requests": [{"name": ACTION, "args": {"request_id": request_id}}],
                        "review_configs": [
                            {"action_name": ACTION, "allowed_decisions": ["respond", "reject"]}
                        ],
                    }
                )
                decisions = result.get("decisions") or []
                fresh = await offload(self.dialog.repo.get, request_id, user)
                if (
                    not fresh
                    or fresh["status"] != "submitted"
                    or not decisions
                    or decisions[0].get("type") != "respond"
                ):
                    await offload(self.dialog.repo.cancel, request_id, user)
                    return {
                        "messages": [
                            ToolMessage(
                                content="Credential authorization was not completed.",
                                tool_call_id=c["id"],
                            )
                            for c in calls
                        ],
                        "jump_to": "end",
                    }
                await self.dialog.checked(fresh)
                if call["name"] == "credential_http":
                    inferred[call["id"]] = slug
        return {"credential_call_skills": inferred}

    async def aafter_agent(self, state: Any, runtime: Any) -> None:
        user = configurable_user_id()
        thread = str((get_config().get("configurable") or {}).get("thread_id") or "")
        scope = task_scope(state.get("messages", []), thread)
        if user is not None and scope:
            await offload(self.dialog.repo.close_scope, user, self.agent_id, scope)

    async def awrap_tool_call(self, request: Any, handler: Any) -> Any:
        thread = str((get_config().get("configurable") or {}).get("thread_id") or "")
        token = credential_scope.set(task_scope(request.state.get("messages", []), thread))
        grant = skill_call.set(None)
        try:
            call = request.tool_call
            name = call["name"]
            if name == "credential_http" and cron_authorization.get() is None:
                user = configurable_user_id()
                scope = credential_scope.get()
                slug = (request.state.get("credential_call_skills") or {}).get(call["id"])
                args = call["args"]
                if user is not None and scope and slug and args.get("skill", slug) in (None, slug):
                    alias = args.get("binding_alias")
                    identity = (user, self.agent_id, thread, scope, call["id"], slug, alias)
                    row = await offload(self.dialog.repo.for_step, identity)
                    if row and row["status"] == "submitted" and not row["closed"]:
                        await self.dialog.checked(row)
                        digest = row["digest"]
                    elif row is None and self._dispatch(request.state, user, thread, scope) == slug:
                        _, digest = await self.dialog.requirement(self.agent_id, slug, alias)
                    else:
                        digest = None
                    if digest:
                        skill_call.set(SkillCall(user, self.agent_id, scope, slug, alias, digest))
                        request = request.override(
                            tool_call={**call, "args": {**args, "skill": slug}}
                        )
            tagged = (getattr(request.tool, "metadata", None) or {}).get("custom_mcp_server")
            if tagged or request.tool is None:
                connections = await self._connections()
                selected = (
                    ({tagged: connections[tagged]} if tagged in connections else {})
                    if tagged
                    else {
                        server: item
                        for server, item in connections.items()
                        if name.startswith(server + "_")
                    }
                )
                if tagged and not selected:
                    raise MossworkError.localized(ErrorCode.FORBIDDEN)
                # The setup operation completes once the separately submitted grant exists.
                if not tagged or name != tagged + "_authorize_connection":
                    tools = await self._authorized_tools(selected, credential_scope.get())
                    target = next((t for t in tools if t.name == name), None)
                    if target is not None:
                        request = request.override(tool=target)
                    elif tagged:
                        raise MossworkError.localized(ErrorCode.CONNECTOR_BROKER_TOOL_UNAVAILABLE)
            return await handler(request)
        finally:
            skill_call.reset(grant)
            credential_scope.reset(token)
