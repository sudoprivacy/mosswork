"""Durable per-account admission and idempotent, FEFO plugin reservations."""

import asyncio

import pytest
from tests.unit.promos.test_event_credits import _db, _priced_user

from octop.infra.credits import billing
from octop.infra.credits.guards import visible_event_tools
from octop.infra.credits.runtime_billing import (
    LEASE_SECONDS,
    _finish,
    _reserve,
    acquire_stream,
    paid_company_call,
    release_stream,
)
from octop.infra.db.pool import SqlitePool
from octop.infra.db.repos._base import now_ts
from octop.infra.errors import ErrorCode, MossworkError


def test_separate_worker_connections_expire_only_dead_leases(tmp_path, monkeypatch):
    db, user = _db(tmp_path)
    other = SqlitePool(db.path)
    monkeypatch.setenv("MOSSWORK_CREDIT_MAX_CONCURRENT_STREAMS", "2")
    first = acquire_stream(db, user, now=10)
    second = acquire_stream(other, user, now=20)
    with pytest.raises(MossworkError) as denied:
        acquire_stream(other, user, now=25)
    assert denied.value.status == 429
    fresh = acquire_stream(other, user, now=10 + LEASE_SECONDS)
    release_stream(db, first)
    with pytest.raises(MossworkError):
        acquire_stream(db, user, now=11 + LEASE_SECONDS)
    release_stream(db, second)
    release_stream(other, fresh)
    other.close()


async def test_wallet_video_limit_only_applies_to_event_users(tmp_path, monkeypatch):
    from octop.infra.db.repos.users import UserRepo

    db, _ = _db(tmp_path)
    employee = UserRepo(db).create(username="employee", role="user")
    event = UserRepo(db).create(username="visitor", role="external_event_user")
    monkeypatch.setenv("MOSSWORK_VIDEO_MAX_SECONDS", "5")
    calls = []

    async def invoke():
        calls.append(1)
        return {"duration": 10}

    try:
        body = {"duration": 10}
        result = await paid_company_call(db, employee, "t", "video", "video", body, invoke)
        assert result == {"duration": 10}
        with pytest.raises(MossworkError) as blocked:
            await paid_company_call(db, event, "t", "video", "video", body, invoke)
        assert blocked.value.status == 422
        assert calls == [1]
    finally:
        db.close()


async def test_plugin_holds_balance_before_provider_and_replays_only_original_result(tmp_path):
    db, user = _priced_user(tmp_path, "plugin:web_search")
    with db.transaction() as conn:
        conn.execute(
            "UPDATE model_pricing SET input_micro_cny_per_1m=75000 WHERE model_ref='plugin:web_search'"
        )
    started = asyncio.Event()
    finish = asyncio.Event()
    calls = []

    async def provider():
        calls.append(1)
        started.set()
        await finish.wait()
        return {"content": "saved"}

    def run(key):
        return paid_company_call(
            db, user, "task", "search", "web_search", {"query": "q", "operation_id": key}, provider
        )

    assert visible_event_tools(
        db, user, [{"name": "company_web_search"}, {"name": "company_generate_image"}]
    ) == [{"name": "company_web_search"}]
    active = asyncio.create_task(run("one"))
    try:
        await started.wait()
        with db.connect() as conn:
            assert billing.spendable_remaining(conn, user, now_ts()) == 25000
        with pytest.raises(MossworkError) as duplicate:
            await run("one")
        assert duplicate.value.status == 409
        with pytest.raises(MossworkError) as unavailable:
            await run("two")
        assert unavailable.value.code == ErrorCode.CREDIT_EXHAUSTED
    finally:
        finish.set()
    assert await active == await run("one") == {"content": "saved"}
    with db.connect() as conn:
        amounts = conn.execute(
            "SELECT delta_micro_cny FROM credit_ledger WHERE user_id=? AND kind='consume'", (user,)
        ).fetchall()
    assert [row[0] for row in amounts] == [-75000]
    assert calls == [1]


async def test_failed_provider_releases_its_allocation(tmp_path):
    db, user = _priced_user(tmp_path, "plugin:voice")
    with db.transaction() as conn:
        conn.execute(
            "UPDATE model_pricing SET input_micro_cny_per_1m=100000 WHERE model_ref='plugin:voice'"
        )

    async def fails():
        raise ValueError("provider unavailable")

    args = db, user, "task", "transcribe", "voice", {"operation_id": "sample"}
    with pytest.raises(ValueError):
        await paid_company_call(*args, fails)
    with db.connect() as conn:
        assert billing.spendable_remaining(conn, user, now_ts()) == 100000
        assert (
            conn.execute("SELECT status FROM credit_plugin_operations").fetchone()[0] == "released"
        )


def test_crashed_plugin_releases_funds_without_repeating_the_unknown_call(tmp_path):
    db, user = _priced_user(tmp_path, "plugin:voice")
    with db.transaction() as conn:
        conn.execute(
            "UPDATE model_pricing SET input_micro_cny_per_1m=60000 WHERE model_ref='plugin:voice'"
        )
    guard, _ = _reserve(db, user, "voice", "unused-task/transcribe/lost", "hash")
    assert guard
    with db.transaction() as conn:
        conn.execute("UPDATE credit_plugin_operations SET expires_at=0")
    with pytest.raises(MossworkError) as lost:
        _reserve(db, user, "voice", "unused-task/transcribe/lost", "hash")
    assert lost.value.status == 409
    billing.expire_all_due(db)
    with pytest.raises(MossworkError) as stale:
        _finish(db, user, "unused-task/transcribe/lost", guard, {"unexpected": "late result"})
    assert stale.value.status == 409
    with db.connect() as conn:
        assert billing.spendable_remaining(conn, user, now_ts()) == 100000
        assert (
            conn.execute("SELECT status FROM credit_plugin_operations").fetchone()[0] == "abandoned"
        )


def test_chat_workspace_and_billable_routes_use_their_own_authorization():
    from octop.infra.credits.guards import external_event_http_denied

    for role in ("external_event_user", "user"):
        for path in (
            "/api/agents/a/threads/t/workspace",
            "/api/agents/a/chat/polish",
            "/api/voice/tts",
        ):
            assert not external_event_http_denied(role, path, promo_registered=True)
        assert external_event_http_denied(role, "/api/agents/a/settings/chat")


async def test_standalone_model_action_settles_streamed_usage(tmp_path):
    from types import SimpleNamespace

    from langchain_core.messages import AIMessageChunk

    from octop.infra.credits.runtime_billing import billable_text_reply
    from octop.infra.db.repos.usage import UsageRepo

    db, user = _priced_user(tmp_path, "p/m")

    class StreamingModel:
        async def astream(self, messages):
            yield AIMessageChunk(content="polished", id="reply-one")
            yield AIMessageChunk(
                content="",
                id="reply-one",
                usage_metadata={"input_tokens": 5, "output_tokens": 3, "total_tokens": 8},
            )

    services = SimpleNamespace(db=db, usage_repo=UsageRepo(db))
    assert (
        await billable_text_reply(
            services, user, "ag-bill", "p/m", StreamingModel(), [], source="polish"
        )
        == "polished"
    )
    with db.connect() as conn:
        assert (
            conn.execute("SELECT total_tokens FROM usage_log WHERE source='polish'").fetchone()[0]
            == 8
        )
        assert (
            conn.execute(
                "SELECT SUM(delta_micro_cny) FROM credit_ledger WHERE kind='consume'"
            ).fetchone()[0]
            == -8
        )
