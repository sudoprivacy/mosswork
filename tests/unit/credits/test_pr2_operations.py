"""Billing operations on both supported backends."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
from pathlib import Path
from typing import Any

import pytest
from fastapi import Request
from tests.support.legacy_recharge import legacy_mock_order

from octop.infra.credits.billing import fefo_debit, wallet_summary
from octop.infra.credits.finance import month_report, month_statement, register_invoice
from octop.infra.credits.operations import approve_batch, import_recharges
from octop.infra.credits.recharge import RechargeService, shanghai_month_bounds
from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import DatabasePool, PostgresPool, SqlitePool
from octop.infra.db.repos.users import UserRepo
from octop.infra.errors import MossworkError
from octop.infra.payments import MOCK_CHANNELS
from octop.infra.payments.webhook import apply_webhook


@pytest.fixture(params=["sqlite", "postgresql"])
def ops_db(request: Any, tmp_path: Path) -> Any:
    pool: DatabasePool
    if request.param == "postgresql":
        url = os.environ.get("MOSSWORK_TEST_DATABASE_URL")
        if not url:
            pytest.skip("dedicated PostgreSQL test database required")
        from tests.integration.test_postgresql_control_plane import _reset_public_schema

        pool = PostgresPool(url)
        _reset_public_schema(pool)
    else:
        pool = SqlitePool(tmp_path / "billing.db")
    try:
        run_migrations(pool)
        users = UserRepo(pool)
        yield (
            pool,
            users.create(username="operator", role="admin", password_hash="x"),
            users.create(username="reviewer", role="admin", password_hash="x"),
        )
    finally:
        pool.close()


def test_batch_dry_run_review_and_replay(ops_db: Any) -> None:
    db, creator, reviewer = ops_db
    payer = UserRepo(db).create(username="recipient", role="external_event_user")
    text = f"user_id,principal_cny,bonus_cny,payment_ref\n{payer},13.50,1.5,batch-ref\n"
    staff_csv = text.replace(f"{payer},13.50", f"{creator},13.50")
    assert not import_recharges(db, staff_csv, "staff", creator, dry_run=True)["valid"]
    assert import_recharges(db, text, "B1", creator, dry_run=True)["valid"]
    result = import_recharges(db, text, "B1", creator, dry_run=False)
    assert import_recharges(db, text, "B1", creator, dry_run=False) == result
    assert wallet_summary(db, payer)["available_micro_cny"] == 0
    with pytest.raises(MossworkError):
        approve_batch(db, result["approval_id"], creator)
    for _ in range(2):
        assert approve_batch(db, result["approval_id"], reviewer)["status"] == "approved"
    assert wallet_summary(db, payer)["available_micro_cny"] == 15_000_000


def test_payment_channels_and_month_lock(ops_db: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    db, uid, _ = ops_db
    monkeypatch.setenv("MOSSWORK_PAYMENT_MOCK", "1")
    key = b"local-test"
    RechargeService(db)
    start, end = shanghai_month_bounds("2026-11")
    for index, channel in enumerate(MOCK_CHANNELS):
        order = legacy_mock_order(
            db,
            user_id=uid,
            amount_micro=10_000_000,
            provider=channel,
            idempotency_key=str(index),
            now=start + 1,
        )
        data = json.dumps(
            {
                "event_id": str(index),
                "order_no": order["order_no"],
                "provider_txn_id": str(index),
                "amount_micro_cny": 10_000_000,
                "paid": True,
                "currency": "CNY",
            }
        ).encode()
        headers = {"X-Mock-Signature": hmac.new(key, data, hashlib.sha256).hexdigest()}
        assert (
            apply_webhook(db, channel, headers, data, secret=key, now=start + 2)["result"]
            == "processed"
        )
        assert (
            apply_webhook(db, channel, headers, data, secret=key, now=start + 2)["result"]
            == "duplicate"
        )
    with db.transaction() as conn:
        fefo_debit(
            conn,
            user_id=uid,
            amount=1_000_000,
            kind="consume",
            now=start + 3,
            model_ref="demo/model",
            dialect=db.dialect,
        )
    with pytest.raises(MossworkError):
        month_report(db, "2026-11", lock_by=uid, now=start + 10)
    report = month_report(db, "2026-11", lock_by=uid, now=end)
    assert report["revenue_micro_cny"] == 1_000_000
    assert month_report(db, "2026-11", lock_by=uid, now=end + 1) == report
    assert month_statement(db, "2026-11", uid)["closing_micro_cny"] == 69_000_000
    invoice = {"user_id": uid, "order_no": order["order_no"], "title": "ACME", "tax_id": "test"}
    assert (
        register_invoice(db, mode="A", month=None, amount=6_000_000, **invoice)["status"]
        == "requested"
    )
    with pytest.raises(MossworkError):
        register_invoice(db, mode="A", month=None, amount=5_000_000, **invoice)
    with pytest.raises(MossworkError):
        register_invoice(db, mode="B", month="2026-11", amount=1, **invoice)


@pytest.mark.parametrize("method", MOCK_CHANNELS[1:])
def test_original_refund_and_channel_day(
    ops_db: Any, method: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from octop.infra.payments import record_mock_channel_paid
    from octop.infra.payments.webhook import (
        cancel_online,
        channel_reconciliation,
        pay_original_refund,
    )

    db, owner, reviewer = ops_db
    monkeypatch.setenv("MOSSWORK_PAYMENT_MOCK", "1")
    service = RechargeService(db)
    payment = legacy_mock_order(
        db, user_id=owner, amount_micro=12_340_000, provider=method, idempotency_key="one"
    )
    record_mock_channel_paid(db, payment["order_no"])
    assert service.get_user_order(owner, payment["order_no"], query=True)["status"] == "credited"
    req = service.request_refund(
        payment["id"],
        amount_micro=2_340_000,
        reason="partial refund",
        actor_id=owner,
        idempotency_key="refund-one",
        payout_method="original",
    )
    service.approve_refund(req["id"], actor_id=reviewer)
    payout = pay_original_refund(db, req["id"], reviewer)
    assert pay_original_refund(db, req["id"], reviewer) == payout
    report = channel_reconciliation(
        db, datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat(), method
    )
    assert report["ledger_micro_cny"] == report["channel_micro_cny"] == 10_000_000
    assert report["differences"] == []
    other = legacy_mock_order(
        db, user_id=owner, amount_micro=10_000_000, provider=method, idempotency_key="two"
    )
    assert cancel_online(db, owner, other["order_no"])["status"] == "closed"


def test_export_preserves_money_and_all_sections(ops_db: Any) -> None:
    from io import BytesIO

    from openpyxl import load_workbook

    from octop.infra.credits.finance import export_month

    db, owner, reviewer = ops_db
    start, _ = shanghai_month_bounds("2026-10")
    service = RechargeService(db)
    order = service.create_offline(
        user_id=owner,
        principal_micro=20_000_000,
        paid_micro=20_000_000,
        method="bank_transfer",
        payment_ref="A",
        payer_name="buyer",
        proof_file_ids=["proof"],
        actor_id=owner,
        idempotency_key="x",
        now=start + 1,
    )
    service.confirm_paid(order["id"], actor_id=reviewer, now=start + 2)
    book = load_workbook(BytesIO(export_month(db, "2026-10")), read_only=True)
    assert len(book.sheetnames) == 8
    assert list(book["充值单"].values)[1][3] == 20_000_000


def test_large_ledger_export_and_summary(ops_db: Any) -> None:
    from io import BytesIO

    from openpyxl import load_workbook

    from octop.infra.credits.finance_reconcile import (
        build_reconciliation_xlsx,
        reconciliation_overview,
    )

    db, user, _ = ops_db
    with db.transaction() as conn:
        series = (
            "SELECT generate_series(1,100000) AS n"
            if db.dialect == "postgresql"
            else "WITH RECURSIVE seq(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM seq WHERE n<100000) SELECT n FROM seq"
        )
        conn.execute(
            f"""INSERT INTO credit_ledger(user_id,kind,delta_micro_cny,balance_after_micro_cny,created_at)
                         SELECT ?,'adjust',0,0,n FROM ({series}) AS generated""",
            (user,),
        )
    report = reconciliation_overview(db, campaign_id=None, start=None, end=None, ledger_limit=20)
    assert report["global_conservation_error_micro_cny"] == 0
    book = load_workbook(
        BytesIO(build_reconciliation_xlsx(db, campaign_id=None, start=None, end=None)),
        read_only=True,
    )
    try:
        assert sum(1 for _ in book["ledger"].values) == 100001
    finally:
        book.close()


def test_large_adjustment_requires_independent_atomic_review(ops_db: Any) -> None:
    from octop.infra.credits.operations import request_wallet_review

    db, creator, reviewer = ops_db
    req = request_wallet_review(
        db,
        kind="wallet_adjust",
        user_id=creator,
        actor_id=creator,
        payload={
            "delta_micro": 5_000_000_000,
            "reason": "service compensation",
            "valid_days": 3,
            "actor": "operator",
            "bucket": "comp",
            "idempotency_key": "adj",
        },
    )
    assert req is not None
    service = RechargeService(db)
    with pytest.raises(MossworkError):
        service.approve_request(req, actor_id=creator)
    for _ in range(2):
        assert service.approve_request(req, actor_id=reviewer)["status"] == "approved"
    assert wallet_summary(db, creator)["available_micro_cny"] == 5_000_000_000


def test_channel_statement_discrepancy_is_persisted(ops_db: Any) -> None:
    from octop.infra.payments.webhook import channel_reconciliation, import_statement

    db, actor, _ = ops_db
    csv = "provider_txn_id,kind,amount_cny,currency\ncharge-one,payment,12.34,CNY\n"
    args = {"day": "2026-11-03", "provider": "stripe", "statement": csv, "actor": actor}
    r = import_statement(db, **args)
    assert r["ledger_micro_cny"] == 0
    assert r["channel_micro_cny"] == 12_340_000
    assert len(r["differences"]) == 1
    assert channel_reconciliation(db, "2026-11-03", "stripe") == r
    assert import_statement(db, **args) == r
    with db.connect() as conn:
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM billing_alerts WHERE kind='channel_difference'"
            ).fetchone()[0]
            == 1
        )


def _reserve_worker(
    dialect: str, target: str, user: int, request_id: str, ready: Any, start: Any, results: Any
) -> None:
    from octop.infra.credits.holds import place_hold

    pool = PostgresPool(target) if dialect == "postgresql" else SqlitePool(Path(target))
    try:
        ready.put(True)
        if not start.wait(30):
            raise RuntimeError("test start timed out")
        try:
            hold = place_hold(
                pool,
                user_id=user,
                request_id=request_id,
                kind="model",
                model_ref="test/model",
                amount=400_000,
                max_slots=3,
            )
            results.put("held" if hold is not None else "disabled")
        except MossworkError as exc:
            results.put(exc.code.value)
    finally:
        pool.close()


def test_five_processes_share_one_prepaid_balance(ops_db: Any) -> None:
    import multiprocessing

    from octop.infra.credits.billing import manual_adjust
    from octop.infra.db.repos.user_policies import UserPolicyRepo

    db, _, _ = ops_db
    user = UserRepo(db).create(username="concurrent", role="external_event_user")
    UserPolicyRepo(db).set(user, "credit_billing", "1")
    manual_adjust(
        db,
        user_id=user,
        delta_micro=1_000_000,
        valid_days=7,
        reason="process test",
        actor="operator",
    )
    target = str(db.path) if db.dialect == "sqlite" else os.environ["MOSSWORK_TEST_DATABASE_URL"]
    ctx = multiprocessing.get_context("spawn")
    ready, start, results = ctx.Queue(), ctx.Event(), ctx.Queue()
    processes = [
        ctx.Process(
            target=_reserve_worker, args=(db.dialect, target, user, str(idx), ready, start, results)
        )
        for idx in range(5)
    ]
    try:
        for proc in processes:
            proc.start()
        for _ in processes:
            ready.get(timeout=30)
        start.set()
        outcomes = sorted(results.get(timeout=30) for _ in processes)
        assert outcomes == ["CREDIT_HOLD_INSUFFICIENT"] * 3 + ["held"] * 2
        assert wallet_summary(db, user)["available_micro_cny"] == 200_000
    finally:
        start.set()
        for proc in processes:
            if proc.pid is not None:
                proc.join(5)
                if proc.is_alive():
                    proc.terminate()
                    proc.join(5)


def test_operator_order_references_and_invoice_response(ops_db: Any) -> None:
    from types import SimpleNamespace

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from octop.api.app import _install_exception_handlers
    from octop.api.deps import current_user, get_server
    from octop.api.routers import billing_admin, event_credits
    from octop.config import MossworkConfig
    from octop.infra.users.identity import User

    db, creator, reviewer = ops_db
    payer = UserRepo(db).create(username="payer", role="external_event_user")
    service = RechargeService(db)
    order = service.create_offline(
        user_id=payer,
        principal_micro=12_340_000,
        paid_micro=12_340_000,
        method="bank_transfer",
        payment_ref="operator-http",
        payer_name="customer",
        proof_file_ids=["proof"],
        idempotency_key="operator-http",
        actor_id=creator,
    )
    service.confirm_paid(order["id"], actor_id=reviewer)
    app = FastAPI()
    app.include_router(billing_admin.router, prefix="/api/admin")
    app.include_router(event_credits.router, prefix="/api/credits")
    _install_exception_handlers(app)
    app.dependency_overrides[get_server] = lambda: SimpleNamespace(
        services=SimpleNamespace(db=db, secret_repo=None, config=MossworkConfig())
    )
    actor = User(creator, "operator", "admin", None)

    def logged_in(request: Request) -> User:
        if request.url.path.startswith("/api/credits/"):
            return User(payer, "payer", "external_event_user", None)
        return actor

    app.dependency_overrides[current_user] = logged_in
    with TestClient(app) as client:
        assert client.get("/api/admin/wallets?q=operator").json()["items"] == []
        assert client.get("/api/admin/wallets?q=pay").json()["items"][0]["user_id"] == payer
        matches = client.get("/api/admin/wallets", params={"q": order["order_no"]}).json()["items"]
        assert [row["user_id"] for row in matches] == [payer]
        detail = client.get(f"/api/admin/wallets/{matches[0]['user_id']}")
        assert detail.status_code == 200
        profile = detail.json()
        assert profile["summary"]["available_micro_cny"] == 12_340_000
        assert profile["recharge_orders"][0]["order_no"] == order["order_no"]
        assert any(row["action"] == "credits.recharge.credit" for row in profile["history"])
        blocked = client.post(
            "/api/admin/recharge-orders",
            json={
                "user_id": creator,
                "principal_cny": "10",
                "paid_cny": "10",
                "method": "bank_transfer",
                "payment_ref": "not-eligible",
                "payer_name": "staff",
                "proof_file_ids": ["proof"],
                "idempotency_key": "not-eligible",
            },
        )
        assert blocked.status_code == 403
        for path in (
            "/api/credits/statements?month=2026-13",
            "/api/admin/finance/summary?month=2026-00",
            "/api/admin/finance/month-end?month=0000-01",
            "/api/admin/finance/export.xlsx?month=9999-12",
            "/api/admin/payments/reconciliation?day=2026-02-29",
        ):
            assert client.get(path).status_code == 422
        for amount in ("abc", "-0.01", "NaN", "1e999"):
            assert (
                client.put("/api/credits/preferences", json={"low_balance_cny": amount}).status_code
                == 422
            )
            assert (
                client.post(
                    "/api/credits/invoices",
                    json={"title": "Demo", "amount_cny": amount, "order_no": order["order_no"]},
                ).status_code
                == 422
            )
            assert (
                client.post(
                    "/api/admin/card-batches",
                    json={
                        "face_value_cny": "10",
                        "sale_price_cny": amount,
                        "quantity": 1,
                        "brand_code": "1234",
                    },
                ).status_code
                == 422
            )
        invoice = client.post(
            "/api/credits/invoices",
            json={"title": "Demo", "amount_cny": "1.00", "order_no": order["order_no"]},
        )
        assert invoice.status_code == 200
        assert isinstance(invoice.json()["id"], int)
        for reference in [order["order_no"], str(order["id"])]:
            refund = client.post(
                f"/api/admin/recharge-orders/{reference}/refunds",
                json={
                    "amount_cny": "1.00",
                    "reason": "duplicate booking",
                    "idempotency_key": reference,
                    "identity_verified": True,
                    "payee_name": "customer",
                },
            )
            assert refund.status_code == 200
            assert refund.json()["payout_method"] == "offline"
            assert (
                client.post(f"/api/admin/refunds/{refund.json()['id']}/reject").status_code == 200
            )
        reverse = client.post(
            f"/api/admin/recharge-orders/{order['order_no']}/reverse",
            json={"reason": "duplicate booking"},
        )
        assert reverse.status_code == 200 and reverse.json()["status"] == "requested"
        ident = reverse.json()["id"]
        repeated = client.post(
            f"/api/admin/recharge-orders/{order['id']}/reverse",
            json={"reason": "duplicate booking"},
        )
        assert repeated.status_code == 200 and repeated.json()["id"] == ident
        with db.connect() as conn:
            assert (
                conn.execute(
                    "SELECT COUNT(*) FROM credit_refunds WHERE order_id=? AND payout_method='reversal'",
                    (order["id"],),
                ).fetchone()[0]
                == 1
            )
        assert client.post(f"/api/admin/refunds/{ident}/approve").status_code == 403
        actor = User(reviewer, "reviewer", "admin", None)
        assert client.post(f"/api/admin/refunds/{ident}/approve").status_code == 200
        assert (
            client.post(
                f"/api/admin/refunds/{ident}/mark-paid", json={"payout_ref": "no-payout"}
            ).status_code
            == 409
        )
        assert (
            client.post(
                "/api/admin/recharge-orders/RCMissing/reverse", json={"reason": "unknown order"}
            ).status_code
            == 404
        )
        assert wallet_summary(db, payer)["available_micro_cny"] == 0


def test_invoice_explains_fully_refunded_order(ops_db: Any) -> None:
    db, creator, reviewer = ops_db
    payer = UserRepo(db).create(username="invoice-refunded", role="external_event_user")
    service = RechargeService(db)
    order = service.create_offline(
        user_id=payer,
        principal_micro=10_000_000,
        paid_micro=10_000_000,
        method="bank_transfer",
        payment_ref="invoice-refunded-ref",
        payer_name="Invoice Refunded",
        proof_file_ids=["proof"],
        idempotency_key="invoice-refunded-order",
        actor_id=creator,
    )
    service.confirm_paid(order["id"], actor_id=reviewer)
    refund = service.request_refund(
        order["id"],
        amount_micro=10_000_000,
        reason="customer refunded",
        actor_id=creator,
        idempotency_key="invoice-refunded-request",
        identity_verified=True,
        payee_name="Invoice Refunded",
    )
    service.approve_refund(refund["id"], actor_id=reviewer)
    with pytest.raises(MossworkError) as error:
        register_invoice(
            db,
            user_id=payer,
            order_no=order["order_no"],
            mode="A",
            month=None,
            amount=1_000_000,
            title="Invoice Refunded",
            tax_id="",
        )
    assert error.value.details["billing_issue"] == "invoice_order_refunded"
    assert "退款" in error.value.localized_message("zh")


def test_locked_workbook_and_cost_are_stable(ops_db: Any) -> None:
    from octop.infra.credits.billing import grant_credit, upsert_pricing
    from octop.infra.credits.finance import export_month, month_report
    from octop.infra.credits.holds import place_hold, settle_hold

    db, _, actor = ops_db
    uid = UserRepo(db).create(username="holder", role="external_event_user")
    start, end = shanghai_month_bounds("2026-01")
    with db.transaction() as c:
        c.execute(
            "INSERT INTO user_policies(policy_id,user_id,name,enabled,value,created_at,updated_at) VALUES ('closed-test',?,'credit_billing',1,'1',1,1)",
            (uid,),
        )
        grant_credit(
            c,
            user_id=uid,
            amount=1000000,
            expires_at=end + 86400,
            source="topup",
            kind="topup",
            now=start + 1,
            bucket="paid",
            dialect=db.dialect,
        )
    upsert_pricing(
        db,
        model_ref="qa/test",
        input_micro=1000000,
        output_micro=1000000,
        cache_read_micro=5000,
        cache_write_micro=5000,
        cost_output_micro=500000,
        enabled=True,
        effective_from=1,
        actor_id=actor,
    )
    hold = place_hold(
        db,
        user_id=uid,
        request_id="lock",
        kind="model",
        model_ref="qa/test",
        amount=100000,
        now=start + 2,
    )
    assert hold is not None
    settle_hold(db, hold, {"output_tokens": 100000}, now=start + 3)
    report = month_report(db, "2026-01", lock_by=actor, now=end + 1)
    assert report["gross_profit_micro_cny"] == 50000
    book = export_month(db, "2026-01")
    with db.transaction() as c:
        grant_credit(
            c,
            user_id=uid,
            amount=234567,
            expires_at=end + 86400,
            source="topup",
            kind="topup",
            now=start + 4,
            bucket="paid",
            dialect=db.dialect,
        )
    assert month_report(db, "2026-01") == report
    assert export_month(db, "2026-01") == book


def test_alert_dispatch_is_local_and_idempotent(
    ops_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import httpx

    from octop.infra.credits.alert_delivery import deliver_alerts

    db, _, _ = ops_db
    seen = []

    def send(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.host)
        return httpx.Response(200, json={"code": 0})

    transport = httpx.MockTransport(send)
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO billing_alerts(event_key,kind,amount_micro_cny,created_at) VALUES('probe','spike',1000000,1)"
        )
    monkeypatch.setenv("MOSSWORK_BILLING_ALERT_WEBHOOK", "https://example.invalid/hook")
    assert deliver_alerts(db, transport=transport) == 0 and not seen
    monkeypatch.setenv(
        "MOSSWORK_BILLING_ALERT_WEBHOOK",
        "https://open.feishu.cn/open-apis/bot/v2/hook/local-fixture",
    )
    assert deliver_alerts(db, transport=transport) == 1
    assert deliver_alerts(db, transport=transport) == 0
    assert seen == ["open.feishu.cn"]


def test_card_issuance_uses_active_distributor_ids(ops_db: Any) -> None:
    from base64 import b64decode
    from io import BytesIO
    from types import SimpleNamespace

    import pyzipper
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from openpyxl import load_workbook

    from octop.api.app import _install_exception_handlers
    from octop.api.deps import current_user, get_server
    from octop.api.routers import billing_admin
    from octop.infra.db.repos.secrets import SecretRepo
    from octop.infra.users.identity import User

    db, creator, _ = ops_db
    app = FastAPI()
    app.include_router(billing_admin.router, prefix="/api/admin")
    _install_exception_handlers(app)
    app.dependency_overrides[get_server] = lambda: SimpleNamespace(
        services=SimpleNamespace(db=db, secret_repo=SecretRepo(db))
    )
    actor = User(creator, "operator", "user", None, permissions=["billing.finance"])
    app.dependency_overrides[current_user] = lambda: actor
    path = "/api/admin/card-batches"
    with TestClient(app, headers={"Accept-Language": "zh"}) as client:
        ids = [
            client.post(
                "/api/admin/channel-partners", json={"name": name, "discount_ppm": 1_000_000}
            ).json()["id"]
            for name in ("ssss", "suspended")
        ]
        with db.transaction() as conn:
            conn.execute("UPDATE channel_partners SET status='suspended' WHERE id=?", (ids[1],))
        assert client.get(f"{path}/partners").status_code == 403
        actor.permissions = ["billing.cards"]
        assert client.get("/api/admin/channel-partners").status_code == 403
        partners = client.get(f"{path}/partners").json()["items"]
        assert partners == [{"id": ids[0], "name": "ssss", "discount_ppm": 1_000_000}]

        batch = {
            "sales_channel": "partner",
            "face_value_cny": "300",
            "sale_price_cny": "300",
            "quantity": 2,
            "brand_code": "0011",
        }
        for fields in ({}, {"partner_id": ids[1]}, {"sales_channel": "gift", "partner_id": ids[0]}):
            rejected = client.post(path, json={**batch, **fields})
            assert rejected.status_code == 422
            assert "渠道商" in rejected.json()["error"]["message"]
        assert client.post(path, json={**batch, "partner_id": "ssss"}).status_code == 422
        created = client.post(path, json={**batch, "partner_id": partners[0]["id"]})
        assert created.status_code == 200 and created.json()["quantity"] == 2
        batch_id = created.json()["id"]
        exported = client.post(f"{path}/{batch_id}/export")
        assert exported.status_code == 200
        package = exported.json()
        with pyzipper.AESZipFile(BytesIO(b64decode(package["package_b64"]))) as archive:
            data = archive.read("cards.xlsx", pwd=package["password"].encode())
        sheet = load_workbook(BytesIO(data)).active
        numbers = [cell.value for cell in sheet["A"][1:]]
        actor.permissions = ["billing.view"]
        listed = client.get("/api/admin/cards", params={"q": batch_id}).json()["items"]
        assert numbers == [card["card_no"] for card in listed]
        assert len(numbers) == 2 and all(n.startswith("0011") and len(n) == 16 for n in numbers)
        actor.permissions = ["billing.cards"]
        for channel in ("direct", "gift"):
            assert client.post(path, json={**batch, "sales_channel": channel}).status_code == 200


def test_batch_outstanding_and_collection_replay(ops_db: Any) -> None:
    from octop.infra.credits.cards import CardService
    from octop.infra.credits.finance import record_collection

    db, admin, reviewer = ops_db
    with db.transaction() as conn:
        partner = conn.execute("""INSERT INTO channel_partners(name,settlement,discount_ppm,credit_limit_micro_cny,created_at,updated_at)
            VALUES('agency','net_terms',900000,100000000,1,1) RETURNING id""").fetchone()[0]
    cards = CardService(db, pepper=b"qa")
    batch = cards.create_batch(
        face_value_micro=10000000,
        sale_price_micro=9000000,
        quantity=1,
        brand_code="1111",
        sales_channel="partner",
        partner_id=partner,
        actor_id=admin,
    )
    bid = batch["id"]
    cards.export_batch(bid, actor_id=admin)
    with db.connect() as conn:
        number = conn.execute(
            "SELECT card_no FROM prepaid_cards WHERE batch_id=?", (bid,)
        ).fetchone()[0]
    cards.stock_out(
        bid,
        card_no_from=number,
        card_no_to=number,
        receiver="agency",
        amount_received_micro=0,
        actor_id=reviewer,
        approver_id=None,
    )
    for _ in range(2):
        assert record_collection(db, bid, 9000000, "test-ref", admin) == {"received": 9000000}
    with pytest.raises(MossworkError):
        record_collection(db, bid, 1, "extra", admin)
    with db.connect() as conn:
        assert (
            conn.execute(
                "SELECT SUM(amount_received_micro_cny) FROM prepaid_card_stock_outs WHERE batch_id=?",
                (bid,),
            ).fetchone()[0]
            == 9000000
        )


def test_red_invoice_is_one_per_refund(ops_db: Any) -> None:
    from octop.infra.credits.finance import register_red_invoice, review_invoice

    db, admin, reviewer = ops_db
    service = RechargeService(db)
    order = service.create_offline(
        user_id=admin,
        principal_micro=10000000,
        paid_micro=10000000,
        method="bank_transfer",
        payment_ref="invoice-receipt",
        payer_name="buyer",
        proof_file_ids=["proof"],
        actor_id=admin,
        idempotency_key="invoice-order",
    )
    service.confirm_paid(order["id"], actor_id=reviewer)
    invoice = register_invoice(
        db,
        user_id=admin,
        order_no=order["order_no"],
        title="QA",
        tax_id="QA",
        mode="A",
        month=None,
        amount=10000000,
    )
    review_invoice(db, invoice["id"], reviewer=reviewer, status="issued", reference="invoice")
    refund = service.request_refund(
        order["id"],
        amount_micro=10000000,
        reason="return payment",
        actor_id=admin,
        idempotency_key="return1",
        payout_method="offline",
        identity_verified=True,
        payee_name="buyer",
    )
    with pytest.raises(MossworkError):
        register_red_invoice(db, refund["id"], "red", admin)
    service.approve_refund(refund["id"], actor_id=reviewer)
    for _ in range(2):
        register_red_invoice(db, refund["id"], "red", reviewer)
    with pytest.raises(MossworkError):
        register_red_invoice(db, refund["id"], "other", reviewer)
    assert service.list_refunds()[0]["red_reference"] == "red"


def test_campaign_pricing_and_enterprise_quota_are_independent(ops_db: Any) -> None:
    from types import SimpleNamespace

    from octop.infra.credits.billing import upsert_pricing
    from octop.infra.credits.guards import begin_billed_stream
    from octop.infra.credits.holds import settle_hold
    from octop.infra.db.repos.usage import UsageRepo
    from octop.infra.db.repos.user_policies import UserPolicyRepo
    from octop.infra.promos.service import PromoService
    from octop.infra.users.model_access import ModelAccess
    from octop.infra.users.resource_policy import assert_token_quota_available

    db, admin, _ = ops_db
    users = UserRepo(db)
    policies = UserPolicyRepo(db)
    access = ModelAccess(SimpleNamespace(db=db, user_repo=users, user_policy_repo=policies))
    employee = users.create(username="employee", role="user")
    policies.set(
        employee, "model_access", json.dumps({"model_refs": ["demo/free"], "revision": "1"})
    )
    policies.set(employee, "credit_billing", "1")
    assert access.filter_refs(employee, ["demo/free", "demo/m"]) == ["demo/free"]
    assert begin_billed_stream(db, employee, "demo/free") is None
    opts = {
        "input_micro": 1_000_000,
        "cache_read_micro": 5_000,
        "cache_write_micro": 50_000,
        "output_micro": 2_000_000,
        "actor_id": admin,
    }
    upsert_pricing(db, model_ref="demo/m", effective_from=1, enabled=True, **opts)
    upsert_pricing(db, model_ref="demo/other", effective_from=1, enabled=True, **opts)
    events = PromoService(db)
    campaign = events.create_campaign(
        admin,
        {
            "name": "Event",
            "slug": "pricing",
            "amount_micro_cny": 2_000_000,
            "status": "active",
            "grant_model_refs": ["demo/m"],
            "auto_redeem_on_claim": True,
        },
    )
    events.issue_batch(campaign["id"], count=1, batch_no="prices", actor_id=admin, code_prefix="PR")
    qr = events.export_rows(campaign["id"], "prices")[0]["qr_token"]
    claim = events.claim(qr_token=qr, phone="13800001902", display_name=None)
    uid = claim["user_id"]
    with db.transaction() as conn:
        conn.execute("DELETE FROM user_policies WHERE user_id=? AND name='credit_billing'", (uid,))
    assert access.filter_refs(uid, ["demo/m", "demo/free", "demo/other", "plugin:image"]) == [
        "demo/m"
    ]
    policies.set(uid, "token_quota", "0")
    assert_token_quota_available(policies, UsageRepo(db), uid)
    hold = begin_billed_stream(db, uid, "demo/m", max_output_tokens=100000)
    assert hold and wallet_summary(db, uid)["reserved_micro_cny"] == 200000
    assert (
        settle_hold(
            db,
            hold,
            {
                "uncached_input_tokens": 10000,
                "cache_read_tokens": 20000,
                "cache_write_tokens": 30000,
                "output_tokens": 40000,
            },
        )
        == 91600
    )
    assert wallet_summary(db, uid)["available_micro_cny"] == 1908400
    upsert_pricing(db, model_ref="demo/m", effective_from=2, enabled=False, **opts)
    assert access.filter_refs(uid, ["demo/m"]) == []
    with pytest.raises(MossworkError):
        begin_billed_stream(db, uid, "demo/m")
    assert access.filter_refs(employee, ["demo/free"]) == ["demo/free"]


def test_wallet_is_event_only_even_with_legacy_policy(ops_db: Any) -> None:
    from types import SimpleNamespace

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from octop.api.app import _install_exception_handlers
    from octop.api.deps import current_user, get_server
    from octop.api.routers import event_credits
    from octop.infra.users.identity import User

    db, admin, _ = ops_db
    staff = UserRepo(db).create(username="enterprise", role="user")
    app = FastAPI()
    _install_exception_handlers(app)
    app.include_router(event_credits.router, prefix="/api/credits")
    app.dependency_overrides[get_server] = lambda: SimpleNamespace(services=SimpleNamespace(db=db))
    actor = User(staff, "enterprise", "user", None)
    app.dependency_overrides[current_user] = lambda: actor
    with TestClient(app) as client:
        for account in (
            User(staff, "enterprise", "user", None),
            User(admin, "operator", "admin", None),
        ):
            actor = account
            for method, path in [
                ("GET", "summary"),
                ("GET", "ledger"),
                ("GET", "recharge-options"),
                ("POST", "recharge-orders"),
                ("POST", "cards/redeem"),
                ("POST", "redeem"),
                ("GET", "statements"),
                ("POST", "invoices"),
                ("GET", "notifications"),
                ("PUT", "preferences"),
            ]:
                assert client.request(method, "/api/credits/" + path).status_code == 403
        with db.transaction() as conn:
            conn.execute("UPDATE users SET promo_registered=1 WHERE id=?", (staff,))
        actor = User(staff, "enterprise", "user", None, promo_registered=True)
        response = client.get("/api/credits/summary")
        assert response.status_code == 200 and response.json()["billing_enabled"]
