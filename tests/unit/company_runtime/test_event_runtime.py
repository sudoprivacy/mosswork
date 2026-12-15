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
    assert response["expert"]["local_tools_only"]
    assert not any(response["expert"]["capabilities"].values())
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
