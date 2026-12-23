"""Wallet and price-version invariants for model calls."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from threading import Barrier
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from tests.unit.credits.test_pr2_operations import ops_db as ops_db

from octop.api.app import _install_exception_handlers
from octop.api.deps import current_user, get_server
from octop.api.routers import billing_admin, event_credits
from octop.infra.credits import billing
from octop.infra.credits.finance import month_report
from octop.infra.credits.guards import begin_billed_stream
from octop.infra.credits.holds import settle_hold
from octop.infra.db.repos._base import now_ts
from octop.infra.db.repos.usage import UsageRepo
from octop.infra.db.repos.users import UserRepo
from octop.infra.errors import ErrorCode, MossworkError
from octop.infra.gateway.process.usage_record import normalize_usage
from octop.infra.users.identity import User

MODEL = "qa/chat"


@pytest.fixture
def wallet(ops_db: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("MOSSWORK_CREDIT_MIN_BALANCE_MICRO", "50000")
    db, admin, _ = ops_db
    uid = UserRepo(db).create(username="payer", role="external_event_user")
    with db.transaction() as conn:
        conn.execute(
            """INSERT INTO agents(agent_id,user_id,name,enabled,created_at,updated_at)
               VALUES('probe',?,'probe',1,1,1)""",
            (uid,),
        )
        billing.grant_credit(
            conn,
            user_id=uid,
            amount=10_000_000,
            expires_at=now_ts() + 86400,
            source="topup",
            kind="topup",
            now=now_ts(),
            bucket="paid",
            dialect=db.dialect,
        )
    return db, admin, uid


def price(db: Any, admin: int, *, output: int = 8_000_000, cap: int | None = None) -> None:
    billing.upsert_pricing(
        db,
        model_ref=MODEL,
        actor_id=admin,
        input_micro=1_000_000,
        output_micro=output,
        cache_read_micro=2_000_000,
        cache_write_micro=3_000_000,
        cost_output_micro=4_000_000,
        enabled=True,
        effective_from=1,
        hold_cap_micro=cap,
        override_reason="trial" if not output else None,
    )


def test_aliases_are_charged_once(wallet: Any) -> None:
    db, admin, uid = wallet
    price(db, admin, output=5_000_000)
    usage = normalize_usage(
        {
            "input_tokens": 10000,
            "output_tokens": 500,
            "input_token_details": {
                "cache_read": 6000,
                "cached_tokens": 6000,
                "text_cache_read": 6000,
            },
        }
    )
    assert usage["uncached_input_tokens"] == 4000
    assert usage["cache_read_tokens"] == 6000
    hold = begin_billed_stream(db, uid, MODEL)
    assert hold is not None
    assert settle_hold(db, hold, usage) == 18_500
    assert billing.wallet_summary(db, uid)["available_micro_cny"] == 9_981_500
    parts = normalize_usage(
        {
            "input_tokens": 100,
            "input_token_details": {
                "text_cache_read": 20,
                "text_cached_tokens": 20,
                "audio_cache_read": 10,
                "cache_write": 80,
                "cache_creation": 80,
            },
        }
    )
    assert (
        parts["cache_read_tokens"],
        parts["cache_write_tokens"],
        parts["uncached_input_tokens"],
    ) == (30, 70, 0)


@pytest.mark.parametrize("free", [True, False])
def test_cost_and_budget_use_the_resolved_model_even_when_free(wallet: Any, free: bool) -> None:
    db, admin, uid = wallet
    price(db, admin, output=0 if free else 8_000_000)
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO model_budgets(model_ref,daily_micro_cny,updated_by,updated_at) VALUES(?,?,?,?)",
            (MODEL, 1_000_000, admin, now_ts()),
        )
    hold = begin_billed_stream(db, uid, "chat", max_output_tokens=150000)
    assert hold is not None
    usage = UsageRepo(db).record(
        user_id=uid,
        agent_id="probe",
        model=MODEL,
        input_tokens=0,
        output_tokens=150000,
        credit_hold_id=hold,
    )
    charge = 0 if free else 1_200_000
    for _ in range(2):
        assert settle_hold(db, hold, {"output_tokens": 150000}, usage) == charge
    with db.connect() as conn:
        row = conn.execute(
            "SELECT sell_micro_cny,cost_micro_cny FROM usage_log WHERE id=?", (usage,)
        ).fetchone()
        assert (row["sell_micro_cny"], row["cost_micro_cny"]) == (charge, 600000)
    assert billing.wallet_summary(db, uid)["available_micro_cny"] == 10_000_000 - charge
    month = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m")
    assert month_report(db, month)["cost_micro_cny"] == 600000
    for ref in (MODEL, "chat"):
        with pytest.raises(MossworkError) as exc:
            begin_billed_stream(db, uid, ref, max_output_tokens=150000)
        assert exc.value.code == ErrorCode.CREDIT_DAILY_CAP_REACHED


@pytest.mark.parametrize("cap", [0, 10000])
def test_concurrent_hold_reuses_reservation_and_freezes_price(wallet: Any, cap: int) -> None:
    db, admin, uid = wallet
    price(db, admin, cap=cap)
    barrier = Barrier(4, timeout=15)

    def reserve(_: int) -> int | None:
        barrier.wait()
        return begin_billed_stream(
            db, uid, MODEL, prompt_tokens=4_000_000, max_output_tokens=1_000_000, request_id="same"
        )

    with ThreadPoolExecutor(max_workers=4) as workers:
        ids = list(workers.map(reserve, range(4)))
    assert len(set(ids)) == 1 and ids[0] is not None
    assert billing.wallet_summary(db, uid)["reserved_micro_cny"] == 50000
    with pytest.raises(MossworkError) as exc:
        price(db, admin, output=9_000_000)
    assert exc.value.code == ErrorCode.PRICING_VERSION_LOCKED
    assert settle_hold(db, ids[0], {"output_tokens": 100}) == 800
    assert billing.wallet_summary(db, uid)["reserved_micro_cny"] == 0


def test_hold_replay_checks_quote_and_cost(wallet: Any) -> None:
    db, admin, uid = wallet
    price(db, admin, cap=1_000_000)

    def reserve(tokens: int) -> int | None:
        return begin_billed_stream(
            db, uid, MODEL, request_id="model-retry", max_output_tokens=tokens
        )

    first = reserve(150_000)
    assert first is not None
    assert reserve(150_000) == first
    # The higher estimate hits the same cap but needs a larger cost budget.
    for tokens in (1_000, 300_000):
        with pytest.raises(MossworkError) as conflict:
            reserve(tokens)
        assert conflict.value.code == ErrorCode.IDEMPOTENCY_CONFLICT
    assert billing.wallet_summary(db, uid)["reserved_micro_cny"] == 1_000_000
    assert settle_hold(db, first, {"output_tokens": 100}) == 800
    assert billing.wallet_summary(db, uid)["reserved_micro_cny"] == 0


@pytest.mark.parametrize("cost", [None, 0, 500_000])
def test_month_counts_missing_cost_once_per_split_call(wallet: Any, cost: int | None) -> None:
    db, admin, uid = wallet
    billing.upsert_pricing(
        db,
        model_ref=MODEL,
        actor_id=admin,
        input_micro=1_000_000,
        output_micro=0,
        cache_read_micro=0,
        cache_write_micro=0,
        cost_input_micro=cost,
        effective_from=1,
        enabled=True,
    )
    ts = now_ts()
    with db.transaction() as conn:
        for _ in range(2):
            billing.grant_credit(
                conn,
                user_id=uid,
                amount=10_000,
                expires_at=ts + 3600,
                source="topup_bonus",
                kind="bonus",
                now=ts,
                bucket="bonus",
                dialect=db.dialect,
            )
    hold = begin_billed_stream(db, uid, MODEL, prompt_tokens=50_000)
    assert hold is not None
    assert settle_hold(db, hold, {"uncached_input_tokens": 50_000}, now=ts) == 50_000
    with db.connect() as conn:
        assert (
            conn.execute("SELECT COUNT(*) FROM credit_ledger WHERE hold_id=?", (hold,)).fetchone()[
                0
            ]
            == 3
        )
    month = datetime.fromtimestamp(ts, ZoneInfo("Asia/Shanghai")).strftime("%Y-%m")
    report = month_report(db, month)
    assert report["missing_cost_count"] == int(cost is None)
    assert report["cost_micro_cny"] == (25_000 if cost else 0)


def test_scheduled_costs_and_price_payloads(ops_db: Any) -> None:
    db, admin, operator = ops_db
    app = FastAPI()
    app.include_router(event_credits.admin_router)
    app.include_router(billing_admin.router)
    _install_exception_handlers(app)
    app.dependency_overrides[get_server] = lambda: SimpleNamespace(services=SimpleNamespace(db=db))
    actor = User(admin, "admin", "admin", None)
    app.dependency_overrides[current_user] = lambda: actor
    future = now_ts() + 3600
    data = {"model_ref": MODEL, "input_cny_per_1m": "2", "effective_from": future}
    with TestClient(app) as c:
        for fields in [
            {"model_ref": "   "},
            {"input_cny_per_1m": "0.0000001"},
            {"cost_cache_read_cny_per_1m": "1e-8"},
            {"effective_from": 2**63},
            {"effective_to": 2**63},
            {"effective_from": -1},
        ]:
            assert c.put("/pricing", json={**data, **fields}).status_code == 422
        assert billing.list_pricing(db) == []
        assert c.put("/pricing", json={**data, "cost_input_cny_per_1m": "1.6"}).status_code == 200
        actor = User(operator, "operator", "user", None, permissions=["billing.pricing"])
        assert c.put("/pricing", json={**data, "cost_input_cny_per_1m": None}).status_code == 403
        assert c.put("/pricing", json={**data, "input_cny_per_1m": "1.5"}).status_code == 422
        saved = c.put("/pricing", json={**data, "input_cny_per_1m": "3"})
        assert saved.status_code == 200
        assert saved.json()["items"][0]["cost_input_cny_per_1m"] == "1.600000"
        price(db, admin)
        budget = c.put(
            "/billing/model-budgets", json={"model_ref": "chat", "daily_micro_cny": 1000000}
        )
        assert budget.status_code == 200
        assert budget.json()["model_ref"] == MODEL
