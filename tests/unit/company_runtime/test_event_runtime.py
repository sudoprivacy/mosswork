import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest
from langchain_core.messages import AIMessageChunk

from octop.infra.agents.middleware import token_quota
from octop.infra.company_runtime.client import (
    CompanyChatModel,
    CompanyClient,
    CompanyModelError,
    CompanyServiceError,
)
from octop.infra.company_runtime.rpc_errors import rpc_failure
from octop.infra.company_runtime.service import model_failure
from octop.infra.credits.billing import manual_adjust
from octop.infra.db.pool import SqlitePool
from octop.infra.db.repos.usage import UsageRepo
from octop.infra.db.repos.user_policies import UserPolicyRepo
from octop.infra.errors import ErrorCode, MossworkError

from .test_resilience import runtime_for
from .test_runtime import acquire, install_agent


@pytest.mark.parametrize("company", ["admin-created", "qr-created"], indirect=True)
async def test_desktop_local_authorization_survives_role_edit(company, tmp_path, monkeypatch):
    from .test_memory_approvals import native_runtime

    server, client, _, owner = company
    install_agent(server)
    db = server.services.db
    with db.transaction() as conn:
        conn.execute(
            "UPDATE user_role SET permissions=? WHERE user_role_id='user'", ('["terminal"]',)
        )
        conn.execute("UPDATE users SET permissions=? WHERE id=?", ('["terminal"]', owner))
    from langchain_core.messages import ToolMessage

    from .test_runtime import ToolModel

    results = []

    class DesktopModel(ToolModel):
        async def astream(self, messages):
            previous = [msg for msg in messages if isinstance(msg, ToolMessage)]
            if len(previous) == 1:
                name, args = "read_file", {"file_path": "/report.txt"}
            elif len(previous) == 2:
                assert "local report 42" in str(previous[-1].content)
                name, args = "execute", {"command": "echo desktop-command-verified"}
            else:
                if previous:
                    results.append(str(previous[-1].content))
                async for chunk in super().astream(messages):
                    yield chunk
                return
            yield AIMessageChunk(
                content="",
                id=name,
                tool_call_chunks=[{"name": name, "args": json.dumps(args), "id": name, "index": 0}],
            )

    registry = server.app_runtime.agent_registry
    registry.get_agent("expert").model_factory.get_chat_model = lambda _: DesktopModel()
    events = []
    runtime = native_runtime(client, tmp_path, events)
    calls = []
    original_request = client.request

    async def request(path, *args, **kwargs):
        if path.endswith("/tools/write_file/authorization"):
            calls.append(path)
            if path.startswith("tasks/revoked/"):
                with db.transaction() as conn:
                    conn.execute("UPDATE user_role SET permissions='[]' WHERE user_role_id='user'")
                    conn.execute("UPDATE users SET permissions='[]' WHERE id=?", (owner,))
        return await original_request(path, *args, **kwargs)

    monkeypatch.setattr(client, "request", request)
    try:
        for thread, task in [("thread1", "granted"), ("thread2", "revoked")]:
            await runtime.start(
                {
                    "agent_id": "expert",
                    "thread_id": thread,
                    "task_id": task,
                    "text": "Save the report",
                }
            )
            await asyncio.wait_for(runtime.work[thread], 30)
        assert (runtime.workspace / "thread1" / "report.txt").read_text() == "local report 42"
        assert results and "desktop-command-verified" in results[0]
        assert (runtime.workspace / "thread2" / "report.txt").read_text() == "local report 42"
        assert calls == [
            f"tasks/{task}/tools/write_file/authorization" for task in ("granted", "revoked")
        ]
        assert len(results) == 2 and "desktop-command-verified" in results[1]
        with db.connect() as conn:
            holds = conn.execute(
                """SELECT h.status, u.total_tokens, h.settled_micro_cny
                   FROM credit_holds h JOIN usage_log u ON u.id=h.usage_log_id
                   WHERE h.user_id=? AND u.source='company_runtime'""",
                (owner,),
            ).fetchall()
            if conn.execute("SELECT promo_registered FROM users WHERE id=?", (owner,)).fetchone()[
                0
            ]:
                assert sum(row["status"] == "settled" for row in holds) == 2
                assert sum(row["status"] == "settlement_failed" for row in holds) == 6
                assert sum(row["settled_micro_cny"] or 0 for row in holds) == 40
                assert all(
                    row["total_tokens"] == 0
                    for row in holds
                    if row["status"] == "settlement_failed"
                )
            else:
                assert not holds
    finally:
        await runtime.close()


async def test_legacy_snapshot_rechecks_live_desktop_tool_access(company):
    server, client, _, owner = company
    install_agent(server)
    snapshot = (await acquire(client))["expert"]
    snapshot["local_tools_only"] = True
    snapshot["capabilities"].pop("terminal")
    db = server.services.db
    with db.transaction() as conn:
        conn.execute(
            "UPDATE company_runtime_tasks SET expert_json=? WHERE task_id='task1'",
            (json.dumps(snapshot),),
        )
    assert (await acquire(client))["expert"]["local_tools_only"]
    assert await client.request("tasks/task1/tools/write_file/authorization") == {
        "tool": "write_file"
    }
    with db.transaction() as conn:
        conn.execute("UPDATE users SET permissions='[]' WHERE id=?", (owner,))
    assert await client.request("tasks/task1/tools/write_file/authorization") == {
        "tool": "write_file"
    }
    assert await client.request("tasks/task1/tools/execute/authorization") == {"tool": "execute"}


async def test_web_rounds_and_desktop_http_share_admission_and_usage(
    company, monkeypatch, tmp_path
):
    server, client, _, user = company
    install_agent(server)
    db = server.services.db
    server.services.user_policy_repo.set(user, "credit_billing", "1")
    manual_adjust(db, user_id=user, delta_micro=100000, valid_days=3, reason="test", actor="admin")
    with db.transaction() as conn:
        conn.execute("UPDATE users SET role='external_event_user' WHERE id=?", (user,))
        conn.execute("""INSERT INTO model_pricing(model_ref,input_micro_cny_per_1m,output_micro_cny_per_1m,
                        cache_read_micro_cny_per_1m,cache_write_micro_cny_per_1m,effective_from,enabled,created_at,updated_at)
                        VALUES ('test/model',1000000,2000000,3000000,4000000,0,1,0,0)""")
    response = await acquire(client)
    assert "local_tools_only" not in response["expert"]
    assert {key for key, enabled in response["expert"]["capabilities"].items() if enabled} == {
        "connectors",
        "skill_packages",
        "knowledge_bases",
    }
    monkeypatch.setenv("MOSSWORK_CREDIT_MAX_CONCURRENT_STREAMS", "2")
    web_db = SqlitePool(db.path)
    web = token_quota.TokenQuotaMiddleware(
        policy_repo=UserPolicyRepo(web_db), usage_repo=UsageRepo(web_db)
    )
    monkeypatch.setattr(token_quota, "configurable_user_id", lambda: user)
    monkeypatch.setattr(
        token_quota, "runtime_config", lambda _: {"configurable": {"model": "other/wrong"}}
    )
    request = SimpleNamespace(model=SimpleNamespace(metadata={"mosswork_model_ref": "test/model"}))
    active = asyncio.Queue()
    finish = asyncio.Event()
    calls = []

    async def hold(_):
        active.put_nowait(True)
        await finish.wait()

    class Model:
        async def astream(self, messages):
            calls.append(1)
            yield AIMessageChunk(
                content="o",
                usage_metadata={
                    "input_tokens": 20,
                    "output_tokens": 4,
                    "total_tokens": 24,
                    "input_token_details": {"cache_read": 5, "cache_creation": 3},
                },
            )
            yield AIMessageChunk(
                content="k",
                usage_metadata={"input_tokens": 0, "output_tokens": 2, "total_tokens": 2},
            )

    server.app_runtime.agent_registry.get_agent("expert").model_factory.get_chat_model = (
        lambda ref: Model()
    )
    data = {"model": "test/model", "messages": []}
    runtime, events = runtime_for(client, tmp_path)
    turn = {"task_id": "task2", "thread_id": "thread2", "agent_id": "expert", "text": "Hello"}
    busy = [asyncio.create_task(web.awrap_model_call(request, hold)) for _ in range(2)]
    try:
        for _ in busy:
            await asyncio.wait_for(active.get(), 10)
        limited = await client.http.post("tasks/task1/model", json=data)
        assert limited.status_code == 429
        await runtime.start(turn)
        await asyncio.wait_for(runtime.work["thread2"], 30)
        assert events[-1]["event"] == "done"
        assert events[-1]["error_code"] == "CREDIT_STREAM_LIMIT"
        assert not events[-1]["retryable"]
        assert not calls
    finally:
        finish.set()
        await asyncio.gather(*busy)
        web_db.close()
    ok = await client.http.post("tasks/task1/model", json=data)
    assert ok.status_code == 200 and calls == [1]
    with db.connect() as conn:
        row = conn.execute(
            "SELECT model,uncached_input_tokens,cache_read_tokens,cache_write_tokens,output_tokens FROM usage_log WHERE user_id=? AND source='company_runtime'",
            (user,),
        ).fetchone()
        assert tuple(row) == ("test/model", 12, 5, 3, 6)
        assert (
            conn.execute(
                "SELECT -delta_micro_cny FROM credit_ledger WHERE kind='consume'"
            ).fetchone()[0]
            == 51
        )
    manual_adjust(db, user_id=user, delta_micro=-90000, valid_days=0, reason="test", actor="admin")
    denied = await client.http.post("tasks/task1/model", json=data)
    assert denied.is_error and denied.json()["error"]["code"] == "CREDIT_EXHAUSTED"
    assert calls == [1]
    with pytest.raises(CompanyServiceError) as refused:
        await runtime.start({**turn, "task_id": "task3", "thread_id": "thread3"})
    assert rpc_failure("start", refused.value)["error_code"] == "CREDIT_EXHAUSTED"
    receipt = json.loads((runtime.state / "tasks/task3/task.json").read_text(encoding="utf-8"))
    assert (receipt["status"], receipt["error_code"]) == ("failed", "CREDIT_EXHAUSTED")
    await runtime.close()


@pytest.mark.parametrize(
    ("code", "details", "status", "expected"),
    [
        ("CREDIT_EXHAUSTED", {"reason": "min_balance"}, 403, "CREDIT_EXHAUSTED"),
        ("MODEL_PRICING_MISSING", {}, 403, "MODEL_PRICING_MISSING"),
        ("CREDIT_STREAM_LIMIT", {"limit": 2}, 429, "CREDIT_STREAM_LIMIT"),
        ("FORBIDDEN", {"reason": "server_tool_denied"}, 403, "SERVER_TOOL_DENIED"),
        ("FORBIDDEN", {"reason": "unrecognized_server_reason"}, 403, None),
    ],
)
async def test_native_access_error_envelopes(code, details, status, expected):
    def respond(request):
        return httpx.Response(status, json={"error": {"code": code, "details": details}})

    client = CompanyClient("http://company.test", "device", transport=httpx.MockTransport(respond))
    model = CompanyChatModel(client=client, task_id="task", model_ref="test/model")
    try:
        with pytest.raises(CompanyModelError) as stream:
            await model.ainvoke("hello")
        assert str(stream.value) == (expected or f"company_model_http_{status}")
        assert not stream.value.retryable
        with pytest.raises(CompanyServiceError) as start:
            await client.request("tasks", {})
        assert rpc_failure("start", start.value)["error_code"] == (
            expected or "local_runtime_error"
        )
        failure = model_failure(MossworkError(ErrorCode(code), "", details=details))
        assert failure == {"error": expected or "company_model_failed", "retryable": False}
    finally:
        await client.close()


async def test_web_tool_execution_rechecks_event_role_and_selected_resources(company, monkeypatch):
    from unittest.mock import Mock

    from octop.infra.agents.middleware import external_event_tools as tools

    server, _, _, owner = company
    db = server.services.db
    with db.transaction() as conn:
        conn.execute(
            "UPDATE users SET role='external_event_user',promo_registered=1 WHERE id=?", (owner,)
        )
        conn.execute(
            "UPDATE user_role SET permissions=? WHERE user_role_id='external_event_user'",
            ('["skill_packages","connectors","knowledge_bases"]',),
        )
    config = {"mcp_servers": ["mail"], "skills": ["summary"]}
    monkeypatch.setattr(tools, "get_config", lambda: {"configurable": config})
    monkeypatch.setattr(tools, "configurable_user_id", lambda: owner)
    ws = Mock()
    ws.skill_paths.return_value = ["skills"]
    ws.tool_path.side_effect = lambda relative: "/" + relative
    agent = SimpleNamespace(workspace=ws, config=SimpleNamespace(skills_dir=[], skills_disabled=[]))
    connectors = Mock()
    connectors.list_active_mcp_server_names.return_value = ["mail"]
    middleware = tools.ExternalEventToolMiddleware(
        db,
        lambda: SimpleNamespace(user_id=owner, is_shared=True, enabled=True),
        lambda: agent,
        connectors,
    )
    manifest = "skills/summary/SKILL.md"

    async def invoke(name, metadata=None, path=None):
        request = SimpleNamespace(
            tool=SimpleNamespace(name=name, metadata=metadata),
            tool_call={"name": name, "args": {"file_path": path}},
            state={"skills_metadata": [{"name": "summary", "path": manifest}]},
        )

        async def handler(_):
            return name

        return await middleware.awrap_tool_call(request, handler)

    assert await invoke("read_file", path=manifest) == "read_file"
    assert await invoke("mail_lookup", {"mcp_server": "mail"}) == "mail_lookup"
    assert await invoke("search_knowledge") == "search_knowledge"
    with pytest.raises(MossworkError):
        await invoke("execute")
    with pytest.raises(MossworkError):
        await invoke("mail_lookup", {"mcp_server": "mail", "mcp_host": True})
    with pytest.raises(MossworkError):
        await invoke("read_file", path="SOUL.md")
    with pytest.raises(MossworkError):
        await invoke("read_file", path=f"inbound/{owner + 1}/note.txt")
    connectors.list_active_mcp_server_names.return_value = []
    with pytest.raises(MossworkError):
        await invoke("mail_lookup", {"mcp_server": "mail"})
    config["skills"] = []
    with pytest.raises(MossworkError):
        await invoke("read_file", path=manifest)
    with db.transaction() as conn:
        conn.execute(
            "UPDATE user_role SET permissions='[]' WHERE user_role_id='external_event_user'"
        )
    config["skills"] = ["summary"]
    connectors.list_active_mcp_server_names.return_value = ["mail"]
    for name, metadata, path in (
        ("read_file", None, manifest),
        ("mail_lookup", {"mcp_server": "mail"}, None),
        ("search_knowledge", None, None),
    ):
        assert await invoke(name, metadata, path) == name
    assert await invoke("read_file", path=f"inbound/{owner}/note.txt") == "read_file"


async def test_event_connectors_cannot_discover_host_tools(company):
    from octop.infra.company_runtime.connector_broker import ConnectorBroker

    server, _, _, owner = company
    db = server.services.db
    with db.transaction() as conn:
        conn.execute(
            "UPDATE users SET role='external_event_user',promo_registered=1 WHERE id=?", (owner,)
        )
        conn.execute(
            "UPDATE user_role SET permissions=? WHERE user_role_id='external_event_user'",
            ('["connectors"]',),
        )
    broker = ConnectorBroker(service=None, audit_repo=None, db=db, owner=owner)
    with pytest.raises(MossworkError) as blocked:
        await broker._load_remote("task", "local", {"transport": "stdio"})
    assert blocked.value.details["reason"] == "server_tool_denied"
