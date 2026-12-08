"""Run one published Enterprise turn with the same graph as a moss-server agent."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from uuid import UUID

from django.conf import settings
from langchain.agents.middleware import AgentMiddleware, hook_config
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from moss_harness import HarnessAgent, HarnessAgentConfig
from octop.infra.agents.providers.store import ProviderStore
from octop.infra.db.pool import PostgresPool
from octop.infra.db.services import RepoBundle
from octop.infra.errors import MossworkError
from octop.infra.users.model_access import ModelAccess
from octop.infra.users.resource_policy import assert_token_quota_available
from psycopg.conninfo import make_conninfo

from .expert_keys import apply_model_key
from .identity import ServiceError

WORKSPACE_TOOLS = frozenset(
    {"ls", "glob", "grep", "read_file", "write_file", "edit_file", "delete"}
)


class PublishedTools(AgentMiddleware):
    """Run file tools in the harness and hand individual connector calls to Enterprise."""

    def __init__(self, schemas: list[dict[str, Any]]) -> None:
        self.schemas = schemas
        self.connectors = {schema["function"]["name"] for schema in schemas}

    async def awrap_model_call(self, request: Any, handler: Any) -> Any:
        files = [tool for tool in request.tools if getattr(tool, "name", None) in WORKSPACE_TOOLS]
        return await handler(request.override(tools=[*files, *self.schemas]))

    @hook_config(can_jump_to=["end"])
    def after_model(self, state: Any, runtime: Any) -> dict[str, str] | None:
        calls = state["messages"][-1].tool_calls
        if len(calls) == 1 and calls[0]["name"] in self.connectors:
            return {"jump_to": "end"}
        return None

    async def awrap_tool_call(self, request: Any, handler: Any) -> Any:
        call = request.tool_call
        if call["name"] in WORKSPACE_TOOLS:
            return await handler(request)
        message = "请单独调用连接器工具。" if call["name"] in self.connectors else "工具未授权。"
        return ToolMessage(content=message, tool_call_id=call["id"], status="error")


def enterprise_turn(payload):
    """Resolve the published model from shared Postgres and execute it in this worker."""
    uid = payload["user_id"]
    ref = payload["manifest"]["model"]
    database = settings.DATABASES["default"]
    conninfo = make_conninfo(
        host=database["HOST"],
        port=database["PORT"],
        dbname=database["NAME"],
        user=database["USER"],
        password=database["PASSWORD"],
    )
    pool = PostgresPool(conninfo, max_size=1)
    try:
        repos = RepoBundle.from_pool(pool)
        credential_id = payload["manifest"].get("model_credential")
        if not credential_id:
            ModelAccess(repos).require(uid, ref)
        assert_token_quota_available(repos.user_policy_repo, repos.usage_repo, uid)
        store = ProviderStore(repos.provider_repo)
        provider_name, _, model = ref.partition("/")
        for provider in store.build_harness_configs():
            if provider.id == provider_name and any(item.id == model for item in provider.models):
                if credential_id:
                    provider = apply_model_key(payload["agent_id"], credential_id, provider)
                result = asyncio.run(_run_graph(payload, provider))
                repos.usage_repo.charge_enterprise_tokens(uid, result["tokens"])
                return result
        raise ServiceError(
            f"当前会话绑定的模型 {ref} 已停用。请使用已发布的可用模型新建对话。", 422
        )
    except MossworkError as exc:
        raise ServiceError(exc.localized_message("zh"), exc.status) from exc
    finally:
        pool.close()


def session_workspace(payload):
    root = Path(settings.ENTERPRISE_WORKSPACE_ROOT)
    path = (
        root
        / str(int(payload["agent_id"]))
        / ("test" if payload["mode"] == "test" else "live")
        / str(int(payload["user_id"]))
        / str(UUID(payload["session_id"]))
    )
    try:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    except OSError as exc:
        raise ServiceError("无法创建会话工作区，请检查 Enterprise 工作区挂载和写入权限。") from exc
    return path


async def _run_graph(payload, provider):
    ref = payload["manifest"]["model"]
    run_id = payload["run_id"]
    capabilities = payload["manifest"]["capabilities"]
    schemas = [
        {
            "type": "function",
            "function": {
                "name": f"cap_{cap['id']}",
                "description": f"{cap['connector']}/{cap['tool']} {cap.get('description', '')}".strip(),
                "parameters": cap.get(
                    "input_schema", {"type": "object", "additionalProperties": True}
                ),
            },
        }
        for cap in capabilities
        if cap["kind"] == "tool" and payload["tool_result"] is None
    ]
    prompt = "\n\n".join(
        [
            payload["manifest"]["prompt"],
            *(c["instruction"] for c in capabilities if c["kind"] != "tool"),
        ]
    )
    messages = []
    for turn in payload["history"]:
        messages.extend([HumanMessage(content=turn["question"]), AIMessage(content=turn["answer"])])
    messages.append(HumanMessage(content=payload["question"]))
    if payload["tool_result"] is not None:
        messages.append(HumanMessage(content="连接器返回的业务数据：\n" + payload["tool_result"]))
    workspace = await asyncio.to_thread(session_workspace, payload)
    config = HarnessAgentConfig(
        name="enterprise",
        workspace_dir=workspace,
        backend={"type": "filesystem", "virtual_mode": True},
        providers=[provider],
        default_model=ref,
        # Surface provider failures to the run instead of storing a retry notice as its answer.
        model_retry_enabled=False,
        system_prompt=prompt,
        middleware=[PublishedTools(schemas)],
        checkpointer=False,
        memory_enabled=False,
        web_search_tools=False,
        team_enabled=False,
        subagents_auto_load=False,
        todos_enabled=False,
    )
    agent = await asyncio.to_thread(HarnessAgent, config)
    try:
        # Session snapshots stay pinned when the expert publishes a newer version.
        await agent.workspace.amkdir("_builtin_skills")
        await agent.workspace.amkdir("skills")
        await agent.workspace.aupload_many(
            [
                (
                    f"skills/{c['id']}/SKILL.md",
                    (
                        f'---\nname: "{c["id"]}"\ndescription: '
                        + json.dumps(c["name"], ensure_ascii=False)
                        + "\n---\n"
                        + c["instruction"]
                    ).encode(),
                )
                for c in capabilities
                if c["kind"] == "skill"
            ]
        )
        state = await agent.graph.ainvoke(
            {"messages": messages}, config={"configurable": {"thread_id": run_id}}
        )
        reply = state["messages"][-1]
    finally:
        await agent.aclose()
    result = {
        "tokens": sum(
            (message.usage_metadata or {}).get("total_tokens", 0)
            for message in state["messages"]
            if isinstance(message, AIMessage)
        )
    }
    if reply.tool_calls:
        if len(reply.tool_calls) != 1:
            raise ValueError("Expected one connector tool call")
        call = reply.tool_calls[0]
        tools = {f"cap_{c['id']}": c["id"] for c in capabilities if c["kind"] == "tool"}
        if not schemas or call["name"] not in tools:
            raise ServiceError("模型返回了未授权的工具。", 403)
        return {**result, "call": {"capability_id": tools[call["name"]], "arguments": call["args"]}}
    from octop.infra.utils.llm_text import llm_text_content

    return {**result, "answer": llm_text_content(reply)}
