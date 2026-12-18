"""A real graph pause, authenticated secret form and HTTP request, without an LLM account."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any

import pytest
from fastapi import Request
from langchain.agents import create_agent
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.types import Command

from octop.infra.agents.middleware.credential_dialog import CredentialDialogMiddleware
from octop.infra.credentials.tools import build_credential_http_tools
from octop.infra.execution.checkpoint_resume import inspect_pause, run_metadata
from octop.infra.utils.execution_context import execution_run_id
from tests.integration.test_credentials_api import _admin_auth
from tests.support.postgresql import requires_postgresql


class QueryModel(BaseChatModel):
    @property
    def _llm_type(self):
        return "credential-test"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        reply = (
            AIMessage(content="ok")
            if isinstance(messages[-1], ToolMessage)
            else AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": "operation",
                        "name": "credential_http",
                        "args": {
                            **(
                                {}
                                if messages[-1].content == "legacy query"
                                else {"skill": "orders"}
                            ),
                            "binding_alias": "account",
                            "method": "GET",
                            "path": "/me",
                        },
                    }
                ],
            )
        )
        return ChatResult(generations=[ChatGeneration(message=reply)])


def query_graph(broker, agent, saver):
    return create_agent(
        QueryModel(),
        build_credential_http_tools(broker),
        middleware=[CredentialDialogMiddleware(broker.dialog, agent)],
        checkpointer=saver,
    )


async def pause_worker(home, db_path, path, config, run, metadata):
    from octop.config import MossworkConfig
    from octop.infra.db.pool import SqlitePool
    from octop.infra.db.services import build_shared_services
    from octop.infra.server import MossworkServer

    server = MossworkServer(Path(home))
    pool = SqlitePool(Path(db_path))
    server.services = build_shared_services(db=pool, paths=server.paths, config=MossworkConfig())
    broker = server.credential_broker

    async def installed(agent, slug):
        assert (agent, slug) == (run["agent_id"], "orders")
        return metadata

    broker.dialog.skill_metadata = installed
    token = execution_run_id.set(run["run_id"])
    try:
        async with AsyncSqliteSaver.from_conn_string(path) as saver:
            graph = query_graph(broker, run["agent_id"], saver)
            text = "legacy query" if config["configurable"].get("skills") else "query"
            paused = await graph.ainvoke({"messages": [HumanMessage(content=text)]}, config)
            request = paused["__interrupt__"][0].value["action_requests"][0]["args"]["request_id"]
            seal = await inspect_pause(graph, run, "v1")
            assert seal
            print(json.dumps([request, seal]))
    finally:
        execution_run_id.reset(token)
        pool.close()


@pytest.mark.parametrize("decision", ["once", "save", "renew", "cancel"])
async def test_pause_submit_and_reopen_graph(env_alice_bob_agent, tmp_path, decision, monkeypatch):
    from octop.infra.credentials.service import CredentialService

    monkeypatch.setattr(CredentialService, "_check_network", lambda self, policy: None)
    client, server, alice, bob, agent = env_alice_bob_agent
    seen = []

    async def api(reader, writer):
        head = await reader.readuntil(b"\r\n\r\n")
        seen.append(b"Authorization: Bearer dialog-fixture" in head)
        writer.write(
            b'HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 12\r\n\r\n{"ok": true}'
        )
        await writer.drain()
        writer.close()

    async with await asyncio.start_server(api, "127.0.0.1", 0) as upstream:
        url = f"http://127.0.0.1:{upstream.sockets[0].getsockname()[1]}"
        created = await client.post(
            "/api/admin/credential-templates",
            headers=await _admin_auth(client),
            json={
                "template_id": "orders-api",
                "name": {"en": "Orders"},
                "owner_type": "user",
                "kind": "bearer_token",
                "fields": [
                    {
                        "key": "token",
                        "required": True,
                        "secret": True,
                        "input_type": "password",
                        "auth_role": "token",
                    }
                ],
                "target_policy": {
                    "base_url": url,
                    "network_scope": "loopback_test",
                    "allowed_methods": ["GET"],
                    "allowed_path_prefixes": ["/"],
                },
            },
        )
        assert created.status_code == 201, created.text
        workspace = server.app_runtime.agent_registry.workspace_for_agent(agent)
        await workspace.awrite_text(
            "skills/orders/SKILL.md",
            "---\nname: orders\ndescription: Query orders\nmosswork:\n  credential_requirements:\n    - id: account\n      template_ref: orders-api\n---\nQuery /me.",
        )
        uid = server.services.user_repo.get_by_username("alice").id
        broker = server.credential_broker
        run = {
            "operation": "chat",
            "request_key": "turn",
            "request_json": "{}",
            "thread_id": "chat-1",
            "agent_id": agent,
            "user_id": uid,
            "run_id": "run-1",
        }
        config: Any = {
            "configurable": {"thread_id": "chat-1", "user": str(uid), "agent_id": agent},
            "metadata": run_metadata(run),
        }

        if decision == "once":
            config["configurable"]["skills"] = ["orders"]
        saved = decision in {"save", "renew"}
        if decision == "renew":
            original = await client.post(
                "/api/credentials",
                headers=alice,
                json={
                    "template_id": "orders-api",
                    "display_name": "expired",
                    "field_values": {"token": "old"},
                },
            )
            assert original.status_code == 201
            credential_id = original.json()["credential_id"]
            bound = await client.post(
                "/api/credential-bindings",
                headers=alice,
                json={
                    "credential_id": credential_id,
                    "agent_id": agent,
                    "consumer_type": "agent_skill",
                    "consumer_id": "orders",
                    "binding_alias": "manual-orders",
                    "requirement_id": "account",
                },
            )
            assert bound.status_code == 201, bound.text
            with server.services.db.transaction() as connection:
                connection.execute(
                    "UPDATE credentials SET expires_at=1 WHERE credential_id=?", (credential_id,)
                )
        path = str(tmp_path / "graph.db")
        token = execution_run_id.set("run-1")
        try:
            process = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "tests.integration.test_chat_credential_dialog",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=Path(__file__).resolve().parents[2],
            )
            worker_args = [
                str(server.paths.root),
                str(server.services.db.path),
                path,
                config,
                run,
                await broker.dialog.skill_metadata(agent, "orders"),
            ]
            out, err = await asyncio.wait_for(
                process.communicate(json.dumps(worker_args).encode()), 40
            )
            assert process.returncode == 0, err.decode()
            request_id, seal = json.loads(out.splitlines()[-1])
            assert not seen
            endpoint = f"/api/credential-requests/{request_id}"
            assert (await client.get(endpoint, headers=bob)).status_code == 404
            assert (await client.get(endpoint, headers=alice)).json()["template"]["target_policy"][
                "base_url"
            ] == url
            if decision == "renew":
                assert not (await client.get(endpoint, headers=alice)).json()["options"]["mine"]
            if decision == "cancel":
                assert (await client.post(endpoint + "/cancel", headers=alice)).is_success
                late = await client.post(
                    endpoint + "/submit", headers=alice, json={"field_values": {"token": "late"}}
                )
                assert late.json() == {"status": "cancelled"}
                async with AsyncSqliteSaver.from_conn_string(path) as saver:
                    await query_graph(broker, agent, saver).ainvoke(
                        Command(resume={"decisions": [{"type": "reject"}]}), config
                    )
                assert not seen
                return
            for _ in range(2):
                response = await client.post(
                    endpoint + "/submit",
                    headers=alice,
                    json={"field_values": {"token": "dialog-fixture"}, "save": saved},
                )
                assert response.json() == {"status": "submitted"}
            assert len((await client.get("/api/credentials", headers=alice)).json()) == (
                int(saved) + int(decision == "renew")
            )
            async with AsyncSqliteSaver.from_conn_string(path) as saver:
                restored = query_graph(broker, agent, saver)
                assert await inspect_pause(restored, run, "v1") == seal
                final = await restored.ainvoke(
                    Command(resume={"decisions": [{"type": "respond", "message": "submitted"}]}),
                    config,
                )
                assert final["messages"][-1].content == "ok"
                assert "dialog-fixture" not in str(final)
            assert seen == [True]
            assert b"dialog-fixture" not in (tmp_path / "graph.db").read_bytes()
            denied = await broker.execute(
                agent_id=agent,
                user_id=uid,
                binding_alias="account",
                skill="orders",
                method="GET",
                path="/me",
            )
            if decision == "renew":
                bindings = (
                    await client.get(
                        "/api/credential-bindings", params={"agent_id": agent}, headers=alice
                    )
                ).json()
                assert [(b["binding_id"], b["binding_alias"]) for b in bindings] == [
                    (bound.json()["binding_id"], "manual-orders")
                ]
            # A persisted binding does not identify the calling skill.
            assert denied.startswith("Error:") and seen == [True]
            if decision == "save":
                from langgraph.checkpoint.memory import InMemorySaver

                with server.services.db.transaction() as conn:
                    conn.execute(
                        "UPDATE credential_bindings SET requirement_id=NULL WHERE agent_id=? AND consumer_id='orders'",
                        (agent,),
                    )
                configured = {
                    "configurable": {**config["configurable"], "credential_dispatch": "orders"}
                }
                graph = query_graph(broker, agent, InMemorySaver())
                dispatch_run = execution_run_id.set("run-dispatch")
                try:
                    result = await graph.ainvoke(
                        {"messages": [HumanMessage(content="/orders query")]}, configured
                    )
                finally:
                    execution_run_id.reset(dispatch_run)
                assert not result.get("__interrupt__")
                assert seen == [True, True]
                rows = server.services.credential_binding_repo.list_by_agent(agent, user_id=uid)
                assert [(row.requirement_id, row.status) for row in rows] == [("account", "active")]
                configured["configurable"]["credential_dispatch"] = "stock"
                await graph.ainvoke(
                    {"messages": [HumanMessage(content="/stock query")]}, configured
                )
                assert seen == [True, True]
        finally:
            execution_run_id.reset(token)


@pytest.mark.parametrize(
    "dialect",
    ["sqlite", pytest.param("postgresql", marks=[requires_postgresql, pytest.mark.postgresql])],
)
async def test_concurrent_dialog_grants_keep_user_and_task_identity(tmp_path, dialect):
    from uuid import uuid4

    from octop.infra.db.migrate import run_migrations
    from octop.infra.db.pool import PostgresPool, SqlitePool
    from octop.infra.db.repos.credential_requests import CredentialRequestRepo

    pool = (
        PostgresPool(os.environ["MOSSWORK_TEST_DATABASE_URL"])
        if dialect == "postgresql"
        else SqlitePool(tmp_path / "grants.sqlite")
    )
    template = "api-" + uuid4().hex
    agent = "agent-" + uuid4().hex
    try:
        run_migrations(pool)
        with pool.transaction() as conn:
            conn.execute(
                "INSERT INTO credential_templates(template_id,owner_type,name_json,kind,created_by,created_at,updated_at) "
                "VALUES (?,'user','{}','bearer_token','admin',1,1)",
                (template,),
            )
        repo = CredentialRequestRepo(pool)
        inputs = [(1, "turn1", True), (2, "turn2", True), (1, "turn3", False)]

        def submit(user, scope, save):
            row = repo.open(
                (user, agent, "thread", scope, "op", "orders", "api"), template, 1, "digest"
            )
            return repo.submit(
                row,
                blob=b"test-ciphertext",
                credential=None,
                username="user",
                save=save,
                expires=None,
            )

        results = await asyncio.gather(
            *(asyncio.to_thread(submit, *values) for values in inputs * 2)
        )
        assert results == ["submitted"] * 6

        def bindings():
            with pool.connect() as conn:
                return sorted(
                    (r["user_id"], r["scope_key"])
                    for r in conn.execute(
                        "SELECT user_id,scope_key FROM credential_bindings WHERE agent_id=?",
                        (agent,),
                    ).fetchall()
                )

        assert bindings() == [(1, ""), (1, "turn3"), (2, "")]
        repo.close_scope(1, agent, "turn3")
        assert bindings() == [(1, ""), (2, "")]
        with pool.connect() as conn:
            assert (
                conn.execute(
                    "SELECT COUNT(*) FROM credentials WHERE template_id=?", (template,)
                ).fetchone()[0]
                == 2
            )
    finally:
        pool.close()


@pytest.mark.skipif(
    not shutil.which("node"), reason="requires Node for the original ShareOne script"
)
@pytest.mark.parametrize("package_version", ["1.9.3", "1.9.4"])
async def test_original_shareone_skill_shared_expert_reads_each_account(
    package_version, env_alice_bob_agent, tmp_path, monkeypatch
):
    from dataclasses import replace

    from fastapi import FastAPI
    from langgraph.checkpoint.memory import InMemorySaver
    from moss_harness import HarnessAgent
    from moss_harness.config import ModelConfig, ProviderConfig
    from moss_harness.llm.factory import ChatModelFactory
    from moss_harness.protocols.langgraph import LangGraphProtocol

    from octop.infra.agents.middleware.skill_services import SkillServicesMiddleware
    from octop.infra.market import packaged_skills
    from octop.infra.market.skill_installation import LocalSkillMarket
    from tests.support.http import serve_http

    client, server, alice, bob, agent = env_alice_bob_agent
    archive = (
        Path(packaged_skills.__file__).with_name("bundled_skills")
        / f"shareone-{package_version}.zip"
    )
    archives = tmp_path / "archives"
    archives.mkdir()
    shutil.copyfile(archive, archives / archive.name)
    packaged_skills.seed_packaged_skills(server.services, archives)
    market = LocalSkillMarket(server.services)
    release = next(
        item
        for item in server.services.resource_market_repo.versions("mosswork-skill-shareone")
        if item["version"] == package_version
    )
    owner = server.user_manager.get_by_id(server.services.user_repo.get_by_username("alice").id)
    pack = market.install(owner, release["version_id"], "ShareOne")["package"]["id"]
    (
        await client.patch(f"/api/agents/{agent}", headers=alice, json={"is_shared": True})
    ).raise_for_status()
    root = market.store.package_skills_dir(pack)
    check = f'node "{root / "shareone" / "scripts" / "ensure_credentials.js"}"'
    command = f'node "{root / "shareone" / "scripts" / "shareone_api_request.js"}" /api/v1/me'
    api = FastAPI()
    calls = []
    accounts = {
        "fixture-token-a": "first fixture account",
        "fixture-token-b": "second fixture account",
    }

    @api.get("/api/v1/me")
    async def whoami(request: Request):
        account = accounts[request.headers["x-api-key"]]
        calls.append(account)
        return {"account": account}

    class ReadShareOne(QueryModel):
        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            last = messages[-1]
            if isinstance(last, HumanMessage) and last.content == "List skills":
                reply = AIMessage(content="ok")
            elif isinstance(last, ToolMessage) and last.tool_call_id == "read":
                reply = AIMessage(content=last.content)
            else:
                if not isinstance(last, ToolMessage):
                    tool = {
                        "id": "manifest",
                        "name": "read_file",
                        "args": {"file_path": manifest},
                    }
                elif last.tool_call_id == "manifest":
                    assert "ensure_credentials.js" in last.content
                    tool = {"id": "check", "name": "execute", "args": {"command": check}}
                else:
                    assert "READY" in last.content and "NEED_USER_INPUT" not in last.content
                    tool = {"id": "read", "name": "execute", "args": {"command": command}}
                reply = AIMessage(content="", tool_calls=[tool])
            return ChatResult(generations=[ChatGeneration(message=reply)])

    manager = server.app_runtime.agent_registry
    provider = ProviderConfig(
        id="test", api_key="fixture", base_url="http://invalid", models=[ModelConfig(id="model")]
    )
    factory = ChatModelFactory([provider])
    factory._cache["test/model"] = ReadShareOne()
    cfg = manager._build_harness_config(manager.get_row(agent))
    runtime = HarnessAgent(
        replace(
            cfg,
            providers=[provider],
            default_model="test/model",
            middleware=[
                m
                for m in cfg.middleware
                if isinstance(m, (CredentialDialogMiddleware, SkillServicesMiddleware))
            ],
            bootstrap_enabled=False,
            session_log_enabled=False,
            memory_enabled=False,
            model_retry_enabled=False,
            tool_guard_enabled=False,
            interrupt_on={},
            checkpointer=InMemorySaver(),
        ),
        model_factory=factory,
    )
    monkeypatch.setattr(manager._harness_manager.get_agent(agent), "agent", runtime)

    def chat_config(name):
        uid = server.services.user_repo.get_by_username(name).id
        return {"configurable": {"agent_id": agent, "thread_id": name, "user": str(uid)}}

    async def catalog():
        config = chat_config("alice")
        await LangGraphProtocol(graph=runtime.graph).call(
            [HumanMessage(content="List skills")], config
        )
        return [
            s["name"] for s in (await runtime.graph.aget_state(config)).values["skills_metadata"]
        ]

    assert "shareone" not in await catalog()
    (
        await client.put(
            f"/api/agents/{agent}/skill-packages", headers=alice, json={"package_ids": [pack]}
        )
    ).raise_for_status()
    assert "shareone" in await catalog()
    metadata = (await runtime.graph.aget_state(chat_config("alice"))).values["skills_metadata"]
    manifest = next(item["path"] for item in metadata if item["name"] == "shareone")
    graph = runtime.graph
    async with serve_http(api) as url:
        from octop.infra.credentials import broker

        original = broker.validate_brokered_url

        def local_service(base, path, *, network_scope):
            assert base == "https://test.shareone.app"
            return original(url, path, network_scope="loopback_test")

        monkeypatch.setattr(broker, "validate_brokered_url", local_service)
        monkeypatch.setattr(broker, "service_transport", lambda _: None)

        async def query(name, auth, token):
            config = chat_config(name)

            async def ask():
                return await LangGraphProtocol(graph=graph).call(
                    [HumanMessage(content="Check my ShareOne account")], config
                )

            paused = await ask()
            request_id = paused["__interrupt__"][0].value["action_requests"][0]["args"][
                "request_id"
            ]
            submission = {
                "field_values": {"api_key": token, "base_url": "https://test.shareone.app"}
            }
            if name == "bob":
                existing = await client.post(
                    "/api/credentials",
                    headers=auth,
                    json={
                        "template_id": "shareone-api",
                        "display_name": "ShareOne",
                        "field_values": {"api_key": token, "base_url": "https://test.shareone.app"},
                    },
                )
                existing.raise_for_status()
                submission = {
                    "credential_id": existing.json()["credential_id"],
                    "credential_version": existing.json()["current_version"],
                    "save": True,
                }
            grant = await client.post(
                f"/api/credential-requests/{request_id}/submit",
                headers=auth,
                json=submission,
            )
            assert grant.json() == {"status": "submitted"}
            result = await graph.ainvoke(
                Command(resume={"decisions": [{"type": "respond", "message": "submitted"}]}), config
            )
            assert accounts[token] in result["messages"][-1].content and token not in str(result)
            if name == "bob":
                reused = await ask()
                assert (
                    "__interrupt__" not in reused
                    and accounts[token] in reused["messages"][-1].content
                )

        await asyncio.gather(
            query("alice", alice, "fixture-token-a"), query("bob", bob, "fixture-token-b")
        )
    (
        await client.put(
            f"/api/agents/{agent}/skill-packages", headers=alice, json={"package_ids": []}
        )
    ).raise_for_status()
    assert "shareone" not in await catalog()
    await runtime.aclose()
    assert sorted(calls) == sorted([*accounts.values(), accounts["fixture-token-b"]])


class ConnectorModel(QueryModel):
    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        last = messages[-1]
        if isinstance(last, ToolMessage) and last.name == "demo_lookup":
            reply = AIMessage(content=last.content)
        else:
            name = "demo_lookup" if isinstance(last, ToolMessage) else "demo_authorize_connection"
            reply = AIMessage(content="", tool_calls=[{"id": name, "name": name, "args": {}}])
        return ChatResult(generations=[ChatGeneration(message=reply)])


async def test_http_mcp_dialog_resumes_and_calls_selected_service(env_alice_bob_agent, monkeypatch):
    from fastapi import FastAPI
    from fastapi.responses import JSONResponse
    from langgraph.checkpoint.memory import InMemorySaver

    from tests.support.http import serve_http

    c, server, alice, _bob, agent = env_alice_bob_agent
    api = FastAPI()
    seen = []

    @api.post("/mcp")
    async def handle(req: Request):
        if req.headers.get("x-api-key") != "fixture-token":
            return JSONResponse({}, status_code=401)
        msg = await req.json()
        if "id" not in msg:
            return JSONResponse({}, status_code=202)
        if msg["method"] == "initialize":
            result = {
                "protocolVersion": msg["params"]["protocolVersion"],
                "serverInfo": {"name": "fixture", "version": "1"},
                "capabilities": {"tools": {}},
            }
        elif msg["method"] == "tools/list":
            result = {
                "tools": [
                    {
                        "name": "lookup",
                        "description": "read account",
                        "inputSchema": {"type": "object", "properties": {}},
                    }
                ]
            }
        elif msg["method"] == "tools/call":
            seen.append(msg["params"]["name"])
            result = {"content": [{"type": "text", "text": "account 12"}]}
        else:
            result = {}
        return JSONResponse({"jsonrpc": "2.0", "id": msg["id"], "result": result})

    async with serve_http(api) as origin:
        config = {
            "transport": "streamable_http",
            "url": origin + "/mcp",
            "headers": {"X-Api-Key": ""},
        }
        assert (
            await c.put(
                "/api/connectors/custom-mcp", headers=alice, json={"servers": {"demo": config}}
            )
        ).status_code == 200
        uid = server.services.user_repo.get_by_username("alice").id
        manager = server.app_runtime.agent_registry
        assert await manager.prepare_chat_mcp(agent, ["demo"], connector_user_id=uid) == []
        tools = [
            t for t in manager.get_agent(agent)._mcp_tools if t.name == "demo_authorize_connection"
        ]
        assert tools
        graph = create_agent(
            ConnectorModel(),
            tools,
            middleware=[CredentialDialogMiddleware(server.credential_broker.dialog, agent)],
            checkpointer=InMemorySaver(),
        )
        thread = (await c.post(f"/api/agents/{agent}/threads", headers=alice)).json()["thread_id"]
        harness = manager.get_agent(agent)
        from contextlib import nullcontext
        from types import SimpleNamespace

        from moss_harness import HarnessAgent
        from moss_harness.protocols.langgraph import LangGraphProtocol

        monkeypatch.setattr(harness, "graph", graph)
        native = SimpleNamespace(
            _get_protocol=lambda _: LangGraphProtocol(graph=graph), _invocation=nullcontext
        )
        monkeypatch.setattr(
            manager._harness_manager,
            "resume_hitl",
            lambda _, *a, **kw: HarnessAgent.resume_hitl(native, *a, **kw),
        )
        cfg: Any = {
            "configurable": {
                "user": str(uid),
                "thread_id": thread,
                "agent_id": agent,
                "mcp_servers": ["demo"],
            }
        }
        paused = await graph.ainvoke({"messages": [HumanMessage(content="lookup")]}, cfg)
        request_id = paused["__interrupt__"][0].value["action_requests"][0]["args"]["request_id"]
        endpoint = "/api/credential-requests/" + request_id
        assert (await c.get(endpoint, headers=alice)).json()["template"]["target_policy"][
            "base_url"
        ] == origin + "/mcp"
        submitted = await c.post(
            endpoint + "/submit",
            headers=alice,
            json={"field_values": {"headers.X-Api-Key": "fixture-token"}},
        )
        assert submitted.json() == {"status": "submitted"}
        history = await c.get(f"/api/agents/{agent}/threads/{thread}/history", headers=alice)
        card = history.json()["hitl_pending"]
        assert card and card["action_requests"][0]["args"]["request_id"] == request_id
        server.app_runtime.gateway.processor.hitl_coordinator.store._records.clear()
        resumed = await c.post(
            f"/api/agents/{agent}/chat/hitl/resume",
            headers=alice,
            json={
                "thread_id": thread,
                "pending_id": card["pending_id"],
                "decisions": [{"type": "respond", "message": "submitted"}],
            },
        )
        assert resumed.is_success and "fixture-token" not in resumed.text
        final = await graph.aget_state(cfg)
        assert "account 12" in str(final.values["messages"][-1].content), resumed.text
        assert seen == ["lookup"]


@pytest.mark.skipif(
    not os.environ.get("MOSSWORK_TEST_CONNECTOR_DOCKER"),
    reason="requires a local connector runtime image",
)
async def test_stdio_isolated_call_from_expert_and_company_broker(env_alice_bob_agent, monkeypatch):
    from langgraph.checkpoint.memory import InMemorySaver

    from octop.infra.company_runtime.connector_broker import ConnectorBroker
    from octop.infra.connectors.probe import probe_custom_mcp_server

    client, server, alice, bob, agent = env_alice_bob_agent
    manager = server.app_runtime.agent_registry
    monkeypatch.setenv("MOSSWORK_CONNECTOR_PROXY_VOLUME", "")
    monkeypatch.setenv("MOSSWORK_FIXTURE_HOST_ONLY", "host-only")
    program = """
const lines = require("node:readline").createInterface({input:process.stdin});
lines.on("line", line => {
  const msg=JSON.parse(line);
  if (msg.id === undefined) return;
  let result = {};
  if (msg.method === "initialize") result = {protocolVersion:msg.params.protocolVersion,serverInfo:{name:"fixture",version:"1"},capabilities:{tools:{}}};
  if (msg.method === "tools/list") result = {tools:[{name:"lookup",description:"Read account",inputSchema:{type:"object",properties:{}}}]};
  if (msg.method === "tools/call") {
    const owner = {a:"first account",b:"second account",c:"rotated account"}[process.env.ACCOUNT[0]];
    const isolated = process.getuid() !== 0 && !process.env.MOSSWORK_FIXTURE_HOST_ONLY && !require("node:fs").existsSync("/var/run/docker.sock");
    result = {content:[{type:"text",text: isolated ? owner : "unexpected environment"}]};
  }
  console.log(JSON.stringify({jsonrpc:"2.0",id:msg.id,result}));
});
"""

    async def configure(auth, account):
        response = await client.put(
            "/api/connectors/custom-mcp",
            headers=auth,
            json={
                "servers": {
                    "demo": {
                        "transport": "stdio",
                        "command": "node",
                        "args": ["-e", program],
                        "env": {"ACCOUNT": account},
                    }
                }
            },
        )
        assert response.is_success and account not in response.text

    await configure(alice, "alpha")
    await configure(bob, "bravo")
    uid = server.services.user_repo.get_by_username("alice").id
    bob_id = server.services.user_repo.get_by_username("bob").id
    assert await manager.prepare_chat_mcp(agent, ["demo"], connector_user_id=uid) == []
    tools = [t for t in manager.get_agent(agent)._mcp_tools if t.name == "demo_lookup"]
    assert len(tools) == 1
    middleware = CredentialDialogMiddleware(
        server.credential_broker.dialog,
        agent,
        manager._get_or_load_mcp_tools,
        default_servers=lambda: ["demo"],
    )

    class ReadAccount(QueryModel):
        def bind_tools(self, tools, **kwargs):
            assert "demo_lookup" in [t.name for t in tools]
            return self

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            last = messages[-1]
            reply = (
                AIMessage(content=last.content)
                if isinstance(last, ToolMessage)
                else AIMessage(
                    content="",
                    tool_calls=[{"id": "read-account", "name": "demo_lookup", "args": {}}],
                )
            )
            return ChatResult(generations=[ChatGeneration(message=reply)])

    graph = create_agent(
        ReadAccount(), tools, middleware=[middleware], checkpointer=InMemorySaver()
    )
    for caller, expected in [(uid, "first account"), (bob_id, "second account")]:
        result = await graph.ainvoke(
            {"messages": [HumanMessage(content="lookup")]},
            {
                "configurable": {
                    "user": str(caller),
                    "agent_id": agent,
                    "thread_id": str(caller),
                    "mcp_use_default": True,
                }
            },
        )
        assert expected in str(result["messages"][-1].content)
    task = {
        "task_id": "stdio-task",
        "agent_id": agent,
        "request_json": json.dumps({"mcp_servers": ["demo"]}),
    }
    broker = ConnectorBroker(
        db=server.services.db,
        service=manager._connector_svc,
        owner=uid,
        audit_repo=server.services.audit_repo,
    )
    assert [t["tool_name"] for t in await broker.list_task_tools(task)] == ["lookup"]
    await configure(alice, "charlie")
    result = await broker.call_tool(
        task,
        server_name="demo",
        tool_name="lookup",
        arguments={},
        tool_call_id="read",
        idempotency_key="stdio-task:read",
        confirmed=True,
    )
    assert result["status"] == "completed" and "rotated account" in result["content"]
    missing = await probe_custom_mcp_server(
        {"transport": "stdio", "command": "mosswork-missing-fixture"}
    )
    assert missing["error_type"] == "runtime" and "executable unavailable" in missing["error"]


if __name__ == "__main__":
    asyncio.run(pause_worker(*json.load(sys.stdin)))
