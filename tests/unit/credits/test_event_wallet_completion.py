"""Exercise the same money and retry invariants using independent database sessions."""

from __future__ import annotations

import io
import json
import os
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import Response
from openpyxl import load_workbook

from octop.api.app import _install_exception_handlers
from octop.api.deps import current_user, get_server
from octop.api.routers import event_credits
from octop.infra.credits import billing
from octop.infra.credits.reconcile import build_reconciliation_xlsx, reconciliation_overview
from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import DatabasePool, PostgresPool, SqlitePool
from octop.infra.db.repos.usage import UsageRepo
from octop.infra.db.repos.users import UserRepo
from octop.infra.errors import ErrorCode, MossworkError
from octop.infra.users.identity import User


@pytest.fixture(params=["sqlite", "postgresql"])
def wallet(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[DatabasePool, int]]:
    monkeypatch.setattr("octop.infra.credits.reconcile.now_ts", lambda: 23)
    pool: DatabasePool
    if request.param == "postgresql":
        url = os.environ.get("MOSSWORK_TEST_DATABASE_URL")
        if not url:
            pytest.skip("dedicated PostgreSQL required")
        from tests.integration.test_postgresql_control_plane import _reset_public_schema

        pool = PostgresPool(url)
        _reset_public_schema(pool)
    else:
        pool = SqlitePool(tmp_path / "wallet.db")
    try:
        run_migrations(pool)
        uid = UserRepo(pool).create(
            username="wallet", password_hash="x", role="external_event_user"
        )
        with pool.transaction() as conn:
            conn.execute(
                "INSERT INTO agents(agent_id,user_id,name,enabled,created_at,updated_at) VALUES('ag',?,'ag',1,1,1)",
                (uid,),
            )
            conn.execute(
                """INSERT INTO user_policies(policy_id,user_id,name,value,created_at,updated_at)
                            VALUES('bill',?,'credit_billing','1',1,1)""",
                (uid,),
            )
            for slug in ("one", "two"):
                conn.execute(
                    """INSERT INTO promo_campaigns(slug,name,amount_micro_cny,created_by,created_at,updated_at)
                                VALUES(?,?,1000000,?,1,1)""",
                    (slug, slug, uid),
                )
        yield pool, uid
    finally:
        pool.close()


def _price(
    pool: DatabasePool,
    uid: int,
    ref: str,
    *,
    rate: int = 1_000_000,
    effective: int = 0,
    enabled: bool = True,
) -> None:
    billing.upsert_pricing(
        pool,
        model_ref=ref,
        input_micro=rate,
        output_micro=rate * 4,
        cache_read_micro=rate * 2,
        cache_write_micro=rate * 3,
        effective_from=effective,
        enabled=enabled,
        actor_id=uid,
    )


def _grant(pool: DatabasePool, uid: int, amount: int, expiry: int, cid: int) -> int:
    with pool.transaction() as conn:
        return billing.grant_credit(
            conn,
            user_id=uid,
            campaign_id=cid,
            amount=amount,
            expires_at=expiry,
            source="voucher",
            kind="redeem",
            now=10,
        )


def _overview(pool: DatabasePool, cid: int | None = None) -> dict[str, Any]:
    return reconciliation_overview(pool, campaign_id=cid, start=None, end=None)


def test_prices_require_provider_and_preserve_four_tiers(wallet: tuple[DatabasePool, int]) -> None:
    pool, uid = wallet
    _price(pool, uid, "a/m", rate=1)
    _price(pool, uid, "a/m", rate=7, effective=200, enabled=False)
    with pool.connect() as conn:
        assert billing.lookup_pricing(conn, "m", 10).model_ref == "a/m"
        assert billing.lookup_pricing(conn, "b/m", 10) is None
        assert billing.lookup_pricing(conn, "a/m", 200) is None
    _price(pool, uid, "b/m")
    with pool.connect() as conn:
        assert billing.lookup_pricing(conn, "m", 10) is None
    a = next(
        item
        for item in billing.list_pricing(pool)
        if item["model_ref"] == "a/m" and item["effective_from"] == 0
    )
    assert a["enabled"] and not a["active"]
    assert [a[k + "_cny_per_1m"] for k in ("input", "cache_read", "cache_write", "output")] == [
        "0.000001",
        "0.000002",
        "0.000003",
        "0.000004",
    ]
    assert a["cache_write_micro_cny_per_1m"] == 3


def test_record_all_then_retry_one_original_price_across_connections(
    wallet: tuple[DatabasePool, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    pool, uid = wallet
    _price(pool, uid, "a/m")
    _grant(pool, uid, 9, 100, 1)
    _grant(pool, uid, 15, 101, 2)
    args = {
        "agent_id": "ag",
        "user_id": uid,
        "input_tokens": 6,
        "uncached_input_tokens": 1,
        "cache_read_tokens": 2,
        "cache_write_tokens": 3,
        "output_tokens": 1,
        "model": "a/m",
        "ts": 20,
        "thread_id": "thread",
        "gateway_call_id": "msg",
    }
    repo = UsageRepo(pool)
    usage, missing = repo.record_many([args, {**args, "model": "b/m", "gateway_call_id": "other"}])
    assert repo.record(**args) == usage
    assert _overview(pool)["unsettled_count"] == 2
    with pytest.raises(MossworkError, match="pricing"):
        billing.settle_usage(pool, usage_log_id=missing, now=21)
    _price(pool, uid, "a/m", rate=3_000_000)
    with monkeypatch.context() as patch:

        def fail(*args: Any, **kwargs: Any) -> None:
            raise RuntimeError("injected ledger failure")

        patch.setattr(billing, "_insert_ledger", fail)
        with pytest.raises(RuntimeError):
            billing.settle_usage(pool, usage_log_id=usage, now=21)
    assert any(
        i["usage_log_id"] == usage and i["last_error"] == "RuntimeError"
        for i in _overview(pool)["settlement_issues"]
    )
    barrier = Barrier(5)

    def settle(_: int) -> int:
        session = SqlitePool(pool.path) if isinstance(pool, SqlitePool) else pool
        try:
            barrier.wait(timeout=10)
            return billing.settle_usage(session, usage_log_id=usage, now=22)
        finally:
            if session is not pool:
                session.close()

    with ThreadPoolExecutor(max_workers=5) as executor:
        assert sorted(executor.map(settle, range(5))) == [0, 0, 0, 0, 18]
    report = _overview(pool)
    assert report["unsettled_count"] == report["settlement_anomaly_count"] == 1
    assert report["settlement_issues"][0]["usage_log_id"] == missing
    assert report["active_remaining_micro_cny"] == 6
    assert _overview(pool, 1)["consumed_micro_cny"] == _overview(pool, 2)["consumed_micro_cny"] == 9
    for cid, amount in [(1, 9), (2, 9), (None, 18)]:
        book = load_workbook(
            io.BytesIO(build_reconciliation_xlsx(pool, campaign_id=cid, start=22, end=22))
        )
        fields = {row[0]: row[1] for row in book["overview"].values}
        assert fields["window_consumed_micro_cny"] == amount
        assert fields["window_delta_micro_cny"] == -amount
        assert fields["conservation_error_micro_cny"] == 0
        assert sum(row[1] for row in list(book["models"].values)[1:]) == amount
        raw = list(book["ledger"].values)
        assert -sum(row[raw[0].index("delta_micro_cny")] for row in raw[1:]) == amount
    _price(pool, uid, "b/m")
    assert billing.settle_usage(pool, usage_log_id=missing, now=23) == 6
    assert billing.settle_usage(pool, usage_log_id=missing, now=23) == 0
    report = _overview(pool)
    assert (report["unsettled_count"], report["settlement_anomaly_count"]) == (0, 1)
    assert report["settlement_issues"][0]["cost_micro_cny"] == 18
    assert report["settlement_issues"][0]["ledger_charge"] == 6
    assert report["conservation_error_micro_cny"] == 0


def test_conservation_for_each_campaign_and_window(
    wallet: tuple[DatabasePool, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    pool, uid = wallet
    _grant(pool, uid, 100_000, 40, 1)

    def adjust(delta: int, cid: int | None = None) -> dict[str, int]:
        return billing.manual_adjust(
            pool,
            user_id=uid,
            delta_micro=delta,
            valid_days=5,
            reason="reconcile",
            actor="admin",
            now=20,
            campaign_id=cid,
        )

    assert adjust(2)["applied_micro_cny"] == 2
    _grant(pool, uid, 57, 180, 2)
    with pytest.raises(MossworkError) as ambiguous:
        adjust(1)
    assert ambiguous.value.details["reason"] == "campaign_id_required"
    adjust(99, 2)
    with pytest.raises(MossworkError) as insufficient:
        adjust(-900, 2)
    assert insufficient.value.code is ErrorCode.CREDIT_ADJUST_INSUFFICIENT
    monkeypatch.setenv("MOSSWORK_CREDIT_ADJUST_ALLOW_PARTIAL", "1")
    assert adjust(-900, 2)["applied_micro_cny"] == -156
    with pytest.raises(MossworkError) as floor:
        billing.assert_credit_precheck(pool, uid, model_ref="absent", now=40)
    assert floor.value.code is ErrorCode.CREDIT_EXHAUSTED and floor.value.status == 403
    for cid, expected in [
        (1, (100000, 2, 100000, 0, 2)),
        (2, (57, 99, 0, 156, 0)),
        (None, (100057, 101, 100000, 156, 2)),
    ]:
        overview = _overview(pool, cid)
        assert (
            tuple(
                overview[k + "_micro_cny"]
                for k in (
                    "redeemed",
                    "positive_adjust",
                    "expired",
                    "negative_adjust",
                    "active_remaining",
                )
            )
            == expected
        )
        assert overview["conservation_error_micro_cny"] == 0
        book = load_workbook(
            io.BytesIO(build_reconciliation_xlsx(pool, campaign_id=cid, start=80, end=90))
        )
        assert book.sheetnames == ["overview", "balances", "models", "ledger"]
        metrics = dict(list(book["overview"].values)[1:])
        assert metrics["conservation_error_micro_cny"] == metrics["window_delta_micro_cny"] == 0
        assert book["ledger"].max_row == 1


def test_adjustment_http_at_zero_and_invalid_amounts(
    wallet: tuple[DatabasePool, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    pool, uid = wallet
    monkeypatch.setattr(billing, "now_ts", lambda: 20)
    monkeypatch.delenv("MOSSWORK_CREDIT_ADJUST_ALLOW_PARTIAL", raising=False)
    app = FastAPI()
    app.include_router(event_credits.admin_router, prefix="/api/admin")
    _install_exception_handlers(app)
    server = SimpleNamespace(services=SimpleNamespace(db=pool, user_repo=UserRepo(pool)))
    app.dependency_overrides[get_server] = lambda: server
    app.dependency_overrides[current_user] = lambda: User(uid, "operator", "admin", None)
    body = {"user_id": uid, "campaign_id": 1, "reason": "correction"}
    with TestClient(app) as client:

        def adjust(value: str) -> Response:
            return client.post("/api/admin/credits/adjust", json={**body, "delta_cny": value})

        for value in (
            "1,000.00",
            "1_000.00",
            "NaN",
            "Infinity",
            "1e1000000",
            "9223372036854.775808",
        ):
            response = adjust(value)
            assert response.status_code == 422
            assert response.json()["error"]["code"] == "CREDIT_ADJUST_AMOUNT_INVALID"
            assert response.json()["error"]["details"]["field"] == "delta_cny"
        assert adjust("0.0000004" + "9" * 35).json()["error"]["code"] == "CREDIT_ADJUST_ZERO"
        assert adjust("-0.0000005").status_code == 409
        monkeypatch.setenv("MOSSWORK_CREDIT_ADJUST_ALLOW_PARTIAL", "1")
        response = adjust("-0.0000005")
        assert response.status_code == 200 and response.json() == {
            "applied_micro_cny": 0,
            "available_micro_cny": 0,
        }

    with pool.connect() as conn:
        rows = conn.execute("SELECT * FROM credit_ledger WHERE user_id=?", (uid,)).fetchall()
        audits = conn.execute(
            "SELECT actor, payload FROM audit_log WHERE action='credits.adjust' AND target=?",
            (str(uid),),
        ).fetchall()
    assert len(rows) == len(audits) == 1
    row = rows[0]
    assert row["kind"] == "adjust" and row["campaign_id"] == 1 and row["grant_id"] is None
    assert row["delta_micro_cny"] == row["balance_after_micro_cny"] == 0
    amounts = {"requested_micro_cny": -1, "applied_micro_cny": 0, "reason": "correction"}
    assert json.loads(row["meta_json"]) == {**amounts, "actor": "operator"}
    assert audits[0]["actor"] == "operator"
    assert json.loads(audits[0]["payload"]) == {**amounts, "delta_micro_cny": 0, "campaign_id": 1}
    book = load_workbook(
        io.BytesIO(build_reconciliation_xlsx(pool, campaign_id=1, start=20, end=20))
    )
    assert book.sheetnames == ["overview", "balances", "models", "ledger"]
    overview = dict(list(book["overview"].values)[1:])
    assert overview["conservation_error_micro_cny"] == overview["window_delta_micro_cny"] == 0
    headers, amounts_row = list(book["balances"].values)
    for field in ("remaining_micro_cny", "available_micro_cny", "reserved_micro_cny"):
        assert amounts_row[headers.index(field)] == 0
    assert book["models"].max_row == 1
    headers, ledger_row = list(book["ledger"].values)
    assert ledger_row[headers.index("id")] == row["id"]
    assert ledger_row[headers.index("delta_micro_cny")] == 0
    assert _overview(pool, 2)["ledger"] == []


def test_preference_for_pending_holds_across_expiry(wallet: tuple[DatabasePool, int]) -> None:
    pool, uid = wallet
    _price(pool, uid, "plugin:web", rate=60_000)
    grant = _grant(pool, uid, 100_000, 30, 1)
    with pool.transaction() as conn:
        conn.execute(
            """INSERT INTO credit_plugin_operations(user_id,operation_key,guard_token,plugin,request_hash,status,
                        pricing_id,amount_micro_cny,expires_at,created_at) VALUES(?,'k','t','web','h','reserved',1,60000,31,20)""",
            (uid,),
        )
        conn.execute("INSERT INTO credit_plugin_allocations VALUES(?,'k',?,60000)", (uid, grant))
    assert billing.wallet_summary(pool, uid, now=25)["available_micro_cny"] == 40_000
    assert billing.wallet_summary(pool, uid, now=30)["available_micro_cny"] == 0
    report = _overview(pool, 1)
    assert report["conservation_error_micro_cny"] == 0 and report["expired_micro_cny"] == 40_000
    assert report["reserved_micro_cny"] == 60_000 and report["available_micro_cny"] == 0
    billing.expire_all_due(pool, now=31)
    with pool.connect() as conn:
        assert (
            conn.execute(
                "SELECT status FROM credit_plugin_operations WHERE user_id=?", (uid,)
            ).fetchone()[0]
            == "abandoned"
        )
    assert _overview(pool, 1)["expired_micro_cny"] == 100_000


def test_concurrent_expiry_adjust_and_usage_debit_the_actual_amount(
    wallet: tuple[DatabasePool, int],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool, uid = wallet
    monkeypatch.setenv("MOSSWORK_CREDIT_ADJUST_ALLOW_PARTIAL", "1")
    _grant(pool, uid, 75, 20, 1)
    _grant(pool, uid, 100, 200, 2)
    _price(pool, uid, "p/m")
    usage = UsageRepo(pool).record(
        agent_id="ag", user_id=uid, input_tokens=40, output_tokens=0, model="p/m", ts=19
    )
    barrier = Barrier(3)

    def apply(kind: str) -> int:
        session = SqlitePool(pool.path) if isinstance(pool, SqlitePool) else pool
        try:
            barrier.wait(timeout=10)
            if kind == "consume":
                return billing.settle_usage(session, usage_log_id=usage, now=20)
            if kind == "adjust":
                return -billing.manual_adjust(
                    session,
                    user_id=uid,
                    delta_micro=-130,
                    valid_days=1,
                    reason="correction",
                    actor="admin",
                    now=20,
                )["applied_micro_cny"]
            billing.wallet_summary(session, uid, now=20)
            return 0
        finally:
            if session is not pool:
                session.close()

    with ThreadPoolExecutor(max_workers=3) as executor:
        consumed, adjusted, _ = executor.map(apply, ["consume", "adjust", "expire"])
    assert consumed + adjusted == 100
    report = _overview(pool)
    assert report["consumed_micro_cny"] == consumed
    assert report["negative_adjust_micro_cny"] == adjusted
    assert report["expired_micro_cny"] == 75
    assert report["active_remaining_micro_cny"] == report["conservation_error_micro_cny"] == 0
    with pool.connect() as conn:
        count = conn.execute("SELECT COUNT(*) FROM credit_ledger WHERE kind='expire'").fetchone()[0]
        assert count == 1


@pytest.mark.parametrize("dialect", ["sqlite", "postgresql"])
def test_upgrade_039_keeps_users_and_identifies_only_previously_billable_usage(
    dialect: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from octop.infra.db import migrate

    db: DatabasePool
    if dialect == "postgresql":
        uri = os.getenv("MOSSWORK_TEST_UPGRADE_DATABASE_URL") or os.getenv(
            "MOSSWORK_TEST_DATABASE_URL"
        )
        if not uri:
            pytest.skip("dedicated PostgreSQL required")
        from tests.integration.test_postgresql_control_plane import _reset_public_schema

        db = PostgresPool(uri)
        _reset_public_schema(db)
    else:
        db = SqlitePool(tmp_path / "upgrade.db")
    discover = migrate._discover
    try:
        with monkeypatch.context() as patch:
            patch.setattr(migrate, "_discover", lambda d: [r for r in discover(d) if r[0] <= 39])
            migrate.run_migrations(db)
        with db.transaction() as conn:
            uid = conn.execute(
                "INSERT INTO users(username,password_hash,role,created_at) VALUES('old','hash','user',1) RETURNING id"
            ).fetchone()[0]
            conn.execute(
                "INSERT INTO agents(agent_id,user_id,name,enabled,created_at,updated_at) VALUES('old-a',?,'old-a',1,1,1)",
                (uid,),
            )
            conn.execute(
                "INSERT INTO usage_log(ts,agent_id,user_id,model) VALUES(1,'old-a',?,'a/m')", (uid,)
            )
        with monkeypatch.context() as patch:
            patch.setattr(migrate, "_discover", lambda d: [r for r in discover(d) if r[0] <= 41])
            migrate.run_migrations(db)
        with db.transaction() as conn:
            conn.execute(
                "INSERT INTO user_policies(policy_id,user_id,name,value,created_at,updated_at) VALUES('p',?,'credit_billing','1',10,10)",
                (uid,),
            )
            older = conn.execute(
                """INSERT INTO usage_log(ts,agent_id,user_id,model,input_tokens,uncached_input_tokens)
                                    VALUES(12,'old-a',?,'a/m',3,3) RETURNING id""",
                (uid,),
            ).fetchone()[0]
            unknown = conn.execute(
                "INSERT INTO usage_log(ts,agent_id,user_id,model) VALUES(12,'old-a',?,'missing') RETURNING id",
                (uid,),
            ).fetchone()[0]
            cid = conn.execute(
                """INSERT INTO promo_campaigns(slug,name,amount_micro_cny,created_by,created_at,updated_at)
                            VALUES('historic','Historic',100000,?,1,1) RETURNING id""",
                (uid,),
            ).fetchone()[0]
            conn.execute(
                """INSERT INTO promo_vouchers(campaign_id,batch_no,qr_token,voucher_code,status,claimed_by_user_id,claimed_at,created_at)
                         VALUES(?,'b','t','c','claimed',?,10,10)""",
                (cid, uid),
            )
            grant = conn.execute(
                """INSERT INTO credit_grants(user_id,source,initial_micro_cny,remaining_micro_cny,expires_at,created_at)
                                  VALUES(?,'manual_adjust',500,500,1000,11) RETURNING id""",
                (uid,),
            ).fetchone()[0]
            conn.execute(
                """INSERT INTO credit_ledger(user_id,grant_id,kind,delta_micro_cny,balance_after_micro_cny,created_at)
                         VALUES(?,?,'adjust',500,500,11)""",
                (uid, grant),
            )
            conn.execute("""INSERT INTO model_pricing(model_ref,input_micro_cny_per_1m,output_micro_cny_per_1m,
                         effective_from,enabled,created_at,updated_at) VALUES('a/m',1000000,0,0,1,1,1)""")
        migrate.run_migrations(db)
        migrate.run_migrations(db)
        with db.connect() as conn:
            assert conn.execute("SELECT version FROM _schema_version").fetchone()[0] == 42
            assert (
                conn.execute("SELECT password_hash FROM users WHERE id=?", (uid,)).fetchone()[0]
                == "hash"
            )
            assert [
                r[0]
                for r in conn.execute(
                    "SELECT usage_log_id FROM credit_usage_settlements ORDER BY usage_log_id"
                )
            ] == [older, unknown]
            assert (
                conn.execute(
                    "SELECT campaign_id FROM credit_ledger WHERE grant_id=?", (grant,)
                ).fetchone()[0]
                == cid
            )
        assert billing.settle_usage(db, usage_log_id=older, now=14) == 3
        assert billing.settle_usage(db, usage_log_id=older, now=15) == 0
        with pytest.raises(MossworkError) as legacy:
            billing.settle_usage(db, usage_log_id=unknown, now=14)
        assert legacy.value.details["reason"] == "legacy_review"
    finally:
        db.close()
