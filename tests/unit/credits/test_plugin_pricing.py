"""Plugin pricing through the same HTTP, tool and wallet code paths as real users."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from langchain_core.messages import ToolMessage
from langgraph.types import Command
from tests.unit.credits.test_pr2_operations import ops_db as ops_db
from tests.unit.promos.test_event_credits import _priced_user

from octop.api.app import _install_exception_handlers
from octop.api.deps import current_user, get_server
from octop.api.routers import event_credits
from octop.infra.agents.middleware import external_event_tools as tools
from octop.infra.credits import billing
from octop.infra.credits.guards import plugin_is_open
from octop.infra.credits.runtime_billing import _finish, _reserve, paid_company_call
from octop.infra.db.repos._base import now_ts
from octop.infra.db.repos.users import UserRepo
from octop.infra.errors import ErrorCode, MossworkError
from octop.infra.users.identity import User


def price(db, actor, ref, start, rate, *, enabled=True, **kwargs):
    return billing.upsert_pricing(
        db,
        model_ref=ref,
        actor_id=actor,
        effective_from=start,
        enabled=enabled,
        input_micro=rate,
        unit_price_micro=rate,
        output_micro=0,
        cache_read_micro=0,
        cache_write_micro=0,
        unit="second" if ref == "plugin:video" else "call",
        **kwargs,
    )


@pytest.mark.parametrize("plugin,units", [("image", 1), ("video", 4)])
async def test_deferred_media_activation_releases_hold_and_preserves_command(
    tmp_path, monkeypatch, plugin, units
):
    ref = f"plugin:{plugin}"
    db, uid = _priced_user(tmp_path, ref)
    try:
        price(db, uid, ref, 1, 10_000, cost_unit_price_micro=2_000)
        monkeypatch.setattr(tools, "get_config", lambda: {"configurable": {"thread_id": "media"}})
        monkeypatch.setattr(tools, "configurable_user_id", lambda: uid)
        row = SimpleNamespace(user_id=uid, enabled=True, is_shared=False)
        mw = tools.ExternalEventToolMiddleware(db, lambda: row, Mock(), Mock())
        name = f"generate_{plugin}"
        args = {"duration": units} if plugin == "video" else {}
        request = SimpleNamespace(tool_call={"name": name, "args": args, "id": "activate"})
        activation = Command(
            update={
                "loaded_tool_names": [name],
                "messages": [
                    ToolMessage(
                        content="tool_schema_not_loaded", tool_call_id="activate", status="error"
                    )
                ],
            }
        )
        before = billing.wallet_summary(db, uid)["available_micro_cny"]
        assert await mw.awrap_tool_call(request, AsyncMock(return_value=activation)) is activation
        wallet = billing.wallet_summary(db, uid)
        assert wallet["reserved_micro_cny"] == 0
        assert wallet["available_micro_cny"] == before

        retry = SimpleNamespace(tool_call={**request.tool_call, "id": "generate"})
        generate = AsyncMock(return_value=ToolMessage(content="done", tool_call_id="generate"))
        for _ in range(2):
            assert (await mw.awrap_tool_call(retry, generate)).content == "done"
        generate.assert_awaited_once()
        with db.connect() as conn:
            rows = conn.execute("SELECT * FROM credit_ledger WHERE kind='consume'").fetchall()
        assert len(rows) == 1
        assert rows[0]["delta_micro_cny"] == -units * 10_000
        assert rows[0]["cost_micro_cny"] == units * 2_000
    finally:
        db.close()


@pytest.mark.parametrize("seconds", [4, 9])
async def test_web_video_uses_tool_duration_and_frozen_price(tmp_path, monkeypatch, seconds):
    db, uid = _priced_user(tmp_path, "plugin:video")
    billing.manual_adjust(
        db, user_id=uid, delta_micro=4_900_000, valid_days=1, reason="test video", actor="qa"
    )
    price(db, uid, "plugin:video", 1, 500_000, cost_unit_price_micro=300_000)
    monkeypatch.setattr(tools, "get_config", lambda: {"configurable": {"thread_id": "test"}})
    monkeypatch.setattr(tools, "configurable_user_id", lambda: uid)
    row = SimpleNamespace(user_id=uid, enabled=True, is_shared=False)
    mw = tools.ExternalEventToolMiddleware(db, lambda: row, Mock(), Mock())
    req = SimpleNamespace(
        tool_call={"name": "generate_video", "args": {"duration": seconds}, "id": "v1"}
    )
    calls = []

    async def generate(_):
        calls.append(1)
        with db.connect() as conn:
            assert billing.spendable_remaining(conn, uid, now_ts()) == 5_000_000 - seconds * 500_000
        price(db, uid, "plugin:video", 2, 750_000)
        return ToolMessage(content="video", tool_call_id="v1")

    try:
        for _ in range(2):
            assert (await mw.awrap_tool_call(req, generate)).content == "video"
        assert len(calls) == 1
        with db.connect() as conn:
            rows = conn.execute("SELECT * FROM credit_ledger WHERE kind='consume'").fetchall()
        assert len(rows) == 1
        assert rows[0]["delta_micro_cny"] == -seconds * 500_000
        assert rows[0]["cost_micro_cny"] == seconds * 300_000
        meta = json.loads(rows[0]["meta_json"])
        assert meta["usage"]["units"] == seconds and not meta["per_call"]
        assert meta["rates"]["effective_from"] == 1
    finally:
        db.close()


async def test_image_tool_bills_one_call_for_multiple_outputs_and_skips_invalid_input(
    tmp_path, monkeypatch
):
    from moss_harness.builtin.tools.media_generation import build_media_generation_tools
    from moss_harness.config import MediaGenerationConfig
    from moss_harness.media.models import MediaGenerationResult, StoredMedia

    db, uid = _priced_user(tmp_path, "plugin:image")
    price(db, uid, "plugin:image", 1, 12000)
    monkeypatch.setattr(tools, "get_config", lambda: {"configurable": {"thread_id": "image"}})
    monkeypatch.setattr(tools, "configurable_user_id", lambda: uid)
    row = SimpleNamespace(user_id=uid, enabled=True, is_shared=False)
    mw = tools.ExternalEventToolMiddleware(db, lambda: row, Mock(), Mock())
    manager = Mock()
    manager.has_route.side_effect = lambda kind: kind == "image"
    manager.route_info.return_value = SimpleNamespace(provider_type="fixture", model="test")
    manager.generate_image = AsyncMock(
        return_value=MediaGenerationResult(
            "image",
            "sample",
            "fixture",
            "fixture",
            "test",
            tuple(StoredMedia(f"{i}.png", f"{i}.png", "image/png", 100) for i in range(2)),
        )
    )
    tool = build_media_generation_tools(Mock(), MediaGenerationConfig(), manager=manager)[0]

    async def generate(key, count):
        call = {
            "name": tool.name,
            "args": {"prompt": "sample", "count": count},
            "id": key,
            "type": "tool_call",
        }
        return await mw.awrap_tool_call(
            SimpleNamespace(tool=tool, tool_call=call), lambda r: tool.ainvoke(r.tool_call)
        )

    try:
        assert (await generate("bad", 0)).status == "error"
        assert billing.wallet_summary(db, uid)["available_micro_cny"] == 100000
        result = await generate("first", 2)
        assert len(json.loads(result.content)["images"]) == 2
        assert await generate("first", 2) == result
        assert billing.wallet_summary(db, uid)["available_micro_cny"] == 88000
        with db.transaction() as conn:
            billing.lock_account(conn, uid, now_ts(), db.dialect)
            conn.execute("UPDATE credit_accounts SET status='frozen' WHERE user_id=?", (uid,))
        with pytest.raises(MossworkError) as err:
            await generate("frozen", 1)
        assert err.value.code == ErrorCode.CREDIT_ACCOUNT_FROZEN
        manager.generate_image.assert_awaited_once()
    finally:
        db.close()


def test_disabled_and_expired_voice_prices_do_not_reopen_legacy_fallback(tmp_path):
    db, uid = _priced_user(tmp_path, "plugin:voice")
    try:
        price(db, uid, "plugin:asr", 1, 2000, enabled=False)
        price(db, uid, "plugin:tts", 1, 3000, effective_to=10)
        with db.connect() as conn:
            assert not plugin_is_open(conn, "asr", 5)
            assert plugin_is_open(conn, "tts", 9)
            assert not plugin_is_open(conn, "tts", 10)
    finally:
        db.close()


def test_revising_an_earlier_version_cannot_reactivate_it_after_a_later_window(tmp_path):
    db, uid = _priced_user(tmp_path, "plugin:image")
    try:
        price(db, uid, "plugin:image", 1, 4000)
        price(db, uid, "plugin:image", 10, 8000, effective_to=20)
        price(db, uid, "plugin:image", 1, 5000)
        with db.connect() as conn:
            assert billing.lookup_pricing(conn, "plugin:image", 9).unit_price_micro_cny == 5000
            assert billing.lookup_pricing(conn, "plugin:image", 10).unit_price_micro_cny == 8000
            assert billing.lookup_pricing(conn, "plugin:image", 20) is None
    finally:
        db.close()


def test_parallel_plugin_reservations_count_towards_the_daily_limit(tmp_path):
    db, uid = _priced_user(tmp_path, "plugin:image")
    try:
        price(db, uid, "plugin:image", 1, 30000)
        with db.transaction() as conn:
            billing.lock_account(conn, uid, now_ts(), db.dialect)
            conn.execute(
                "UPDATE credit_accounts SET daily_cap_micro_cny=50000 WHERE user_id=?", (uid,)
            )
        guard, _ = _reserve(db, uid, "image", "first", "1")
        with pytest.raises(MossworkError) as err:
            _reserve(db, uid, "image", "second", "2")
        assert err.value.code == ErrorCode.CREDIT_DAILY_CAP_REACHED
        assert billing.wallet_summary(db, uid)["reserved_micro_cny"] == 30000
        _finish(db, uid, "first", guard, None)
        assert billing.wallet_summary(db, uid)["reserved_micro_cny"] == 0
        assert _reserve(db, uid, "image", "second", "2")[0]
    finally:
        db.close()


async def test_company_search_provider_error_cannot_be_billed_as_content(tmp_path, monkeypatch):
    from moss_harness.builtin.tools import web_search

    from octop.infra.company_runtime import company_tools

    db, uid = _priced_user(tmp_path, "plugin:web_search")
    price(db, uid, "plugin:web_search", 1, 10000)
    provider = SimpleNamespace(
        name="searchfree_search",
        ainvoke=AsyncMock(return_value="Error: searchfree returned HTTP 503."),
    )
    monkeypatch.setattr(web_search, "load_web_search_tools", lambda _: [provider])
    svc = SimpleNamespace(
        services=SimpleNamespace(db=db), owner=uid, require_capability=AsyncMock()
    )
    try:
        with pytest.raises(MossworkError):
            await company_tools.search(svc, "task", {"query": "test", "operation_id": "1"})
        assert billing.wallet_summary(db, uid)["available_micro_cny"] == 100000
        assert provider.ainvoke.await_count == 1
    finally:
        db.close()


@pytest.mark.parametrize("policy,paid", [("paid_first", 80000), ("promo_first_fefo", 20000)])
async def test_plugin_split_debit_respects_policy_and_records_cost_once(
    tmp_path, monkeypatch, policy, paid
):
    db, uid = _priced_user(tmp_path, "plugin:image")
    monkeypatch.setenv("MOSSWORK_CREDIT_DEDUCTION_POLICY", policy)
    try:
        price(db, uid, "plugin:image", 1, 120000, cost_unit_price_micro=50000)
        with db.transaction() as conn:
            billing.grant_credit(
                conn,
                user_id=uid,
                amount=80000,
                expires_at=0,
                source="topup",
                kind="topup",
                bucket="paid",
                now=now_ts(),
            )
        await paid_company_call(
            db,
            uid,
            "task",
            "image",
            "image",
            {"operation_id": "img"},
            AsyncMock(return_value={"status": "completed"}),
        )
        with db.connect() as conn:
            rows = conn.execute("SELECT * FROM credit_ledger WHERE kind='consume'").fetchall()
        assert len(rows) == 2
        assert sum(r["cost_micro_cny"] or 0 for r in rows) == 50000
        assert sum(-r["delta_micro_cny"] for r in rows if r["bucket"] == "paid") == paid
        assert billing.wallet_summary(db, uid)["available_micro_cny"] == 60000
    finally:
        db.close()


async def test_plugin_price_api_to_wallet_and_replay(ops_db):
    db, admin, _ = ops_db
    uid = UserRepo(db).create(username="plugin-user", role="external_event_user")
    billing.manual_adjust(
        db, user_id=uid, delta_micro=1000000, valid_days=1, reason="test", actor="qa"
    )
    app = FastAPI()
    app.include_router(event_credits.admin_router, prefix="/api/admin")
    _install_exception_handlers(app)
    actor = User(admin, "operator", "user", None, permissions=["billing.pricing"])
    app.dependency_overrides[current_user] = lambda: actor
    app.dependency_overrides[get_server] = lambda: SimpleNamespace(services=SimpleNamespace(db=db))
    path = "/api/admin/pricing"
    with TestClient(app) as client:
        for invalid in ("0", "0.0000001", "NaN", "1e99", "-1"):
            data = {"model_ref": "plugin:image", "input_cny_per_1m": "1", "unit_price_cny": invalid}
            assert client.put(path, json=data).status_code == 422
        for plugin in ("image", "video", "web_search", "asr", "tts"):
            payload = {
                "model_ref": "plugin:" + plugin,
                "input_cny_per_1m": "0.010001",
                "unit_price_cny": "0.010001",
                "cost_unit_price_cny": "0.005",
                "effective_from": 1,
            }
            actor.permissions = ["billing.pricing"]
            assert client.put(path, json=payload).status_code == 403
            actor.permissions.append("billing.finance")
            assert (
                client.put(path, json={**payload, "cost_unit_price_cny": "0.02"}).status_code == 422
            )
            saved = client.put(path, json=payload)
            assert saved.status_code == 200
            row = next(r for r in saved.json()["items"] if r["model_ref"] == "plugin:" + plugin)
            assert row["unit"] == ("second" if plugin == "video" else "call")
            assert row["per_call"] == (plugin != "video")
            invoke = AsyncMock(return_value={"ok": True})
            for _ in range(2):
                await paid_company_call(
                    db, uid, "test", plugin, plugin, {"operation_id": "1", "duration": 6}, invoke
                )
            invoke.assert_awaited_once()
            assert client.put(path, json=payload).status_code == 409
        assert billing.wallet_summary(db, uid)["available_micro_cny"] == 1000000 - 10001 * 10
        page = billing.ledger_page(db, uid, page=1, page_size=10, kind="consume")
        for item in page["items"]:
            assert item["meta"]["rates"]["unit_price_micro_cny"] == 10001
            assert "operation_key" not in item["meta"]
            assert not any(key.startswith("cost_") for key in item["meta"]["rates"])
        with db.connect() as conn:
            ledger = conn.execute(
                "SELECT delta_micro_cny, cost_micro_cny FROM credit_ledger WHERE kind='consume'"
            ).fetchall()
        assert len(ledger) == 5
        assert sum(r["cost_micro_cny"] for r in ledger) == 50000
