"""Regression coverage for the card release and refund accounting boundaries."""

from __future__ import annotations

import json
import time
from datetime import datetime
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from tests.unit.credits.test_billing_ops import _export_cards
from tests.unit.credits.test_fuiou import Gateway
from tests.unit.credits.test_pr2_operations import ops_db as ops_db

from octop.api.app import _install_exception_handlers
from octop.api.deps import current_user, get_server
from octop.api.routers import billing_admin
from octop.config import FuiouConfig, MossworkConfig
from octop.infra.credits.billing import fefo_debit, wallet_summary
from octop.infra.credits.cards import CardService
from octop.infra.credits.finance import month_report
from octop.infra.credits.recharge import RechargeService, shanghai_month_bounds
from octop.infra.db.repos.secrets import SecretRepo
from octop.infra.db.repos.users import UserRepo
from octop.infra.errors import MossworkError
from octop.infra.payments.fuiou import CONFIG_KEY
from octop.infra.payments.merchant import WeChat
from octop.infra.payments.webhook import (
    apply_webhook,
    cancel_online,
    pay_original_refund,
    sweep_refunds,
)
from octop.infra.users.identity import User


def test_fuiou_refund_window_and_offline_identity(ops_db: Any) -> None:
    db, admin, reviewer = ops_db
    service = RechargeService(db)
    service._fuiou = FuiouConfig(
        merchant_code="merchant",
        public_base="https://pay.example.test",
        private_key="private",
        fuiou_public_key="public",
        refund_window_days=90,
    )
    old = {
        "channel": "online",
        "method": "fuiou_wechat",
        "created_at": int(time.time()) - 91 * 86400,
    }
    assert service.refund_policy(old)["original_available"] is False
    with pytest.raises(MossworkError) as expired:
        service._validate_payout(old, "original", 1_000_000)
    assert expired.value.details["billing_issue"] == "refund_window_expired"
    user_id = UserRepo(db).create(username="identity-check", role="external_event_user")
    order = service.create_offline(
        user_id=user_id,
        principal_micro=1_000_000,
        paid_micro=1_000_000,
        method="bank_transfer",
        payment_ref="identity-check",
        payer_name="identity-check",
        proof_file_ids=["qa"],
        idempotency_key="identity-check",
        actor_id=admin,
    )
    service.confirm_paid(order["id"], actor_id=reviewer)
    app = FastAPI()
    app.include_router(billing_admin.router)
    _install_exception_handlers(app)
    app.dependency_overrides[get_server] = lambda: SimpleNamespace(
        services=SimpleNamespace(db=db, secret_repo=None, config=MossworkConfig())
    )
    app.dependency_overrides[current_user] = lambda: User(admin, "operator", "admin", None)
    with TestClient(app) as client:
        response = client.post(
            f"/recharge-orders/{order['order_no']}/refunds",
            json={
                "amount_cny": "1",
                "reason": "identity check",
                "idempotency_key": "identity-refund",
            },
        )
    assert response.status_code == 422
    assert response.json()["error"]["details"]["billing_issue"] == "identity_verification_required"


def test_wechat_abnormal_is_not_a_final_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    gateway = WeChat("wechat_native", {})
    monkeypatch.setattr(gateway, "api", lambda *_: {"status": "ABNORMAL"})
    assert gateway.query_refund({}, "refund", "receipt") == "processing"


def test_failed_late_payment_refund_never_credits_wallet(
    ops_db: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    db, _, _ = ops_db
    uid = UserRepo(db).create(username="late", role="external_event_user")
    gateway = Gateway()
    gateway.refund_cents = gateway.order_cents
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda _, req: gateway.handle(req))
    repo = SecretRepo(db)
    repo.put(CONFIG_KEY, json.dumps(gateway.config()).encode())
    svc = RechargeService(db, repo)
    method = "fuiou_wechat"
    order = svc.create_online(
        user_id=uid, amount_micro=12_340_000, provider=method, idempotency_key="late"
    )
    cancel_online(db, uid, order["order_no"], secret_repo=repo)
    gateway.paid = True
    msg = gateway.envelope(
        {
            "order_id": order["order_no"],
            "order_date": gateway.order["order_date"],
            "order_amt": gateway.order_cents,
            "order_st": "1",
        }
    )
    result = apply_webhook(db, method, {}, json.dumps(msg).encode(), secret_repo=repo)
    assert result["result"] == "paid_after_close"
    assert sweep_refunds(db, repo) == 0
    envelope = gateway.envelope
    monkeypatch.setattr(gateway, "envelope", lambda msg: envelope(dict(msg, refund_st="6")))
    assert sweep_refunds(db, repo) == 0
    assert svc.list_refunds()[0]["status"] == "failed"
    assert svc.get_user_order(uid, order["order_no"])["status"] == "closed"
    assert wallet_summary(db, uid)["available_micro_cny"] == 0


@pytest.mark.parametrize("reverse", [False, True])
def test_direct_release_and_multiple_losses(ops_db: Any, reverse: bool) -> None:
    db, creator, operator = ops_db
    uid = UserRepo(db).create(username="recipient", role="external_event_user")
    cards = CardService(db, pepper=b"test")
    bid = cards.create_batch(
        face_value_micro=10_000_000,
        sale_price_micro=9_000_000,
        quantity=2,
        brand_code="0057",
        sales_channel="direct",
        actor_id=creator,
    )["id"]
    pins = _export_cards(cards, bid, actor_id=creator)["pins"]
    first, second = [p["card_no"] for p in pins]

    def release(number: str, amount: int, receiver: str = "  agent  ") -> None:
        cards.stock_out(
            bid,
            card_no_from=number,
            card_no_to=number,
            receiver=receiver,
            amount_received_micro=amount,
            actor_id=operator,
            approver_id=None,
        )

    release(first, 9_000_000)
    for amount in [0, 1, 9_000_001]:
        with pytest.raises(MossworkError) as invalid:
            release(second, amount)
        assert "9.00" in invalid.value.localized_message("zh")
    with pytest.raises(MossworkError):
        release(second, 9_000_000, "  ")
    with pytest.raises(MossworkError):
        cards.redeem(user_id=uid, **pins[1], client_ip="127.0.0.1")
    with db.connect() as conn:
        rows = conn.execute("SELECT receiver FROM prepaid_card_stock_outs").fetchall()
        assert [r["receiver"] for r in rows] == ["agent"]
    release(second, 9_000_000)
    for pin in pins:
        cards.redeem(user_id=uid, **pin, client_ip="127.0.0.1")
    for number in (first, second):
        cards.report_loss(number, actor_id=operator)
    a, b = (second, first) if reverse else (first, second)
    cards.set_status(a, "active", actor_id=operator)
    assert wallet_summary(db, uid)["account_status"] == "frozen"
    cards.set_status(b, "active", actor_id=operator)
    assert wallet_summary(db, uid)["available_micro_cny"] == 20_000_000
    cards.report_loss(a, actor_id=operator)
    with db.transaction() as conn:
        conn.execute(
            "UPDATE credit_accounts SET frozen_by=?, frozen_reason='manual' WHERE user_id=?",
            (creator, uid),
        )
    cards.set_status(a, "active", actor_id=operator)
    assert wallet_summary(db, uid)["account_status"] == "frozen"


@pytest.mark.parametrize("use_bonus", [False, True])
def test_split_refund_and_offline_replay(
    ops_db: Any, monkeypatch: pytest.MonkeyPatch, use_bonus: bool
) -> None:
    monkeypatch.setenv("MOSSWORK_CREDIT_REFUND_DEDUCT_USED_BONUS", "1" if use_bonus else "0")
    db, creator, reviewer = ops_db
    uid = UserRepo(db).create(username="payer", role="external_event_user")
    service = RechargeService(db)
    fields: dict[str, Any] = {
        "user_id": uid,
        "principal_micro": 100_000_000,
        "paid_micro": 100_000_000,
        "bonus_micro": 20_000_000,
        "bonus_valid_days": 30,
        "method": "bank_transfer",
        "payment_ref": "transfer",
        "payer_name": "payer",
        "proof_file_ids": ["proof"],
        "idempotency_key": "transfer",
        "actor_id": creator,
    }
    oid = service.create_offline(**fields)["id"]
    assert service.create_offline(**fields)["id"] == oid
    for name in ("paid_micro", "bonus_micro", "bonus_valid_days"):
        with pytest.raises(MossworkError) as conflict:
            service.create_offline(**{**fields, name: fields[name] + 1})
        assert conflict.value.status == 409
    service.confirm_paid(oid, actor_id=reviewer)
    if use_bonus:
        with db.transaction() as conn:
            fefo_debit(
                conn,
                user_id=uid,
                amount=4_000_000,
                kind="consume",
                bucket="bonus",
                now=int(time.time()),
                dialect=db.dialect,
            )
    installment = 29_000_000 if use_bonus else 30_000_000
    for i in range(4):
        rid = service.request_refund(
            oid,
            amount_micro=25_000_000,
            reason="partial refund",
            actor_id=creator,
            idempotency_key=f"refund-{i}",
            identity_verified=True,
            payee_name="payer",
        )["id"]
        service.approve_refund(rid, actor_id=reviewer)
        assert wallet_summary(db, uid)["available_micro_cny"] == (3 - i) * installment
        with db.connect() as conn:
            claw = conn.execute(
                "SELECT bonus_clawback_micro_cny FROM credit_refunds WHERE id=?", (rid,)
            ).fetchone()
            assert claw[0] == 5_000_000


@pytest.mark.parametrize("price", [80_000_000, 79_000_000, 0])
def test_card_credit_and_return(ops_db: Any, price: int) -> None:
    db, creator, reviewer = ops_db
    uid = UserRepo(db).create(username="recipient", role="external_event_user")
    cards = CardService(db, pepper=b"test")
    bid = cards.create_batch(
        face_value_micro=100_000_000,
        sale_price_micro=price,
        quantity=1,
        brand_code="0057",
        sales_channel="direct" if price else "gift",
        actor_id=creator,
        bonus_micro=20_000_000,
    )["id"]
    pin = _export_cards(cards, bid, actor_id=creator)["pins"][0]
    number = pin["card_no"]
    cards.stock_out(
        bid,
        card_no_from=number,
        card_no_to=number,
        receiver="desk",
        amount_received_micro=price,
        actor_id=reviewer,
        approver_id=None,
    )
    redeemed = cards.redeem(user_id=uid, **pin, client_ip="127.0.0.1")
    assert wallet_summary(db, uid)["available_micro_cny"] == 120_000_000
    service = RechargeService(db)
    oid = service.resolve_order_id(redeemed["order_no"])

    def request_return() -> int:
        return int(
            cards.register_return(
                card_no=number,
                actor_id=creator,
                identity_verified=True,
                payee_name="recipient",
                payout_method="offline",
            )["refund_id"]
        )

    if not price:
        with pytest.raises(MossworkError):
            request_return()
        assert not service.list_refunds()
        return
    if price == 79_000_000:
        for amount in (10_000_000, 19_000_000, 50_000_000):
            rid = service.request_refund(
                oid,
                amount_micro=amount,
                reason="partial return",
                actor_id=creator,
                idempotency_key=str(amount),
                identity_verified=True,
                payee_name="recipient",
            )["id"]
            service.approve_refund(rid, actor_id=reviewer)
            service.mark_refund_paid(rid, payout_ref=str(amount), actor_id=reviewer)
    else:
        first = request_return()
        assert request_return() == first
        service.reject_refund(first, actor_id=reviewer)
        second = request_return()
        assert first != second and request_return() == second
        assert [r["status"] for r in service.list_refunds()] == ["requested", "rejected"]
        service.approve_refund(second, actor_id=reviewer)
        service.mark_refund_paid(second, payout_ref="transfer", actor_id=reviewer)
    assert wallet_summary(db, uid)["available_micro_cny"] == 0
    assert service.list_orders(status="refunded")[0]["refunded_micro_cny"] == price
    with pytest.raises(MossworkError):
        service.request_refund(
            oid,
            amount_micro=20_000_000,
            reason="extra refund",
            actor_id=creator,
            idempotency_key="extra",
            identity_verified=True,
            payee_name="recipient",
        )


def test_refund_validation_summary_and_pending_sibling(ops_db: Any) -> None:
    db, creator, reviewer = ops_db
    uid = UserRepo(db).create(username="payer", role="external_event_user")
    service = RechargeService(db)
    order = service.create_offline(
        user_id=uid,
        principal_micro=20_000_000,
        paid_micro=20_000_000,
        method="bank_transfer",
        payment_ref="bank",
        payer_name="payer",
        proof_file_ids=["proof"],
        idempotency_key="bank",
        actor_id=creator,
    )
    service.confirm_paid(order["id"], actor_id=reviewer)
    app = FastAPI()
    app.include_router(billing_admin.router)
    _install_exception_handlers(app)
    app.dependency_overrides[get_server] = lambda: SimpleNamespace(
        services=SimpleNamespace(db=db, secret_repo=None, config=MossworkConfig())
    )
    app.dependency_overrides[current_user] = lambda: User(creator, "operator", "admin", None)
    url = f"/recharge-orders/{order['order_no']}/refunds"
    body = {
        "amount_cny": "3",
        "reason": "test refund",
        "idempotency_key": "one",
        "identity_verified": True,
        "payee_name": "payer",
    }
    with TestClient(app) as c:
        for fields in [
            {"amount_cny": "0"},
            {"payout_method": "unknown"},
            {"payout_method": "reversal"},
        ]:
            assert c.post(url, json={**body, **fields}).status_code == 422
        assert c.post(url, json=dict(body, payout_method="original")).status_code == 409
        assert service.list_refunds() == []
        one = c.post(url, json=body).json()["id"]
        two = c.post(url, json=dict(body, idempotency_key="two")).json()["id"]
        month = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m")
        assert c.get("/finance/summary", params={"month": month}).json()["recharged_cny"] == "20.00"
        with db.transaction() as conn:
            conn.execute("UPDATE credit_refunds SET payout_method='original' WHERE id=?", (one,))
        with pytest.raises(MossworkError):
            service.approve_refund(one, actor_id=reviewer)
        assert wallet_summary(db, uid)["available_micro_cny"] == 20_000_000
        assert service.approve_refund(two, actor_id=reviewer)["order_status"] == "refunding"
        service.reject_refund(one, actor_id=reviewer)
        assert service.get_user_order(uid, order["order_no"])["status"] == "partially_refunded"


@pytest.mark.parametrize("expired", [True, False])
def test_failed_original_restores_only_the_actual_debit(
    ops_db: Any, monkeypatch: pytest.MonkeyPatch, expired: bool
) -> None:
    db, creator, reviewer = ops_db
    uid = UserRepo(db).create(username="payer", role="external_event_user")
    gateway = Gateway()
    gateway.order_cents = "1000"
    gateway.refund_cents = "500"
    monkeypatch.setenv(
        "MOSSWORK_CREDIT_RECHARGE_PACKAGES",
        json.dumps([{"paid_micro_cny": 10_000_000, "bonus_micro_cny": 2_000_000}]),
    )
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda _, req: gateway.handle(req))
    repo = SecretRepo(db)
    repo.put(CONFIG_KEY, json.dumps(gateway.config()).encode())
    svc = RechargeService(db, repo)
    order = svc.create_online(
        user_id=uid, amount_micro=10_000_000, provider="fuiou_wechat", idempotency_key="online"
    )
    gateway.paid = True
    svc.get_user_order(uid, order["order_no"], query=True)
    assert wallet_summary(db, uid)["available_micro_cny"] == 12_000_000
    rid = svc.request_refund(
        order["id"],
        amount_micro=5_000_000,
        reason="test refund",
        actor_id=creator,
        idempotency_key="refund",
    )["id"]
    svc.approve_refund(rid, actor_id=reviewer)
    assert sweep_refunds(db, repo) == 0
    assert sweep_refunds(db, repo) == 0
    assert wallet_summary(db, uid)["available_micro_cny"] == 6_000_000
    if expired:
        with db.transaction() as conn:
            conn.execute("UPDATE credit_grants SET expires_at=1 WHERE bucket='bonus'")
        assert wallet_summary(db, uid)["available_micro_cny"] == 5_000_000
    month = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m")
    _, end = shanghai_month_bounds(month)
    locked = month_report(db, month, lock_by=reviewer, now=end)
    assert locked["refund_micro_cny"] == 5_000_000
    monkeypatch.setattr("octop.infra.payments.webhook.now_ts", lambda: end + 1)
    envelope = gateway.envelope
    monkeypatch.setattr(gateway, "envelope", lambda msg: envelope(dict(msg, refund_st="6")))
    assert sweep_refunds(db, repo) == 0
    assert svc.list_refunds()[0]["status"] == "failed"
    following = datetime.fromtimestamp(end, ZoneInfo("Asia/Shanghai")).strftime("%Y-%m")
    assert month_report(db, month) == locked
    assert month_report(db, following)["refund_micro_cny"] == -5_000_000
    assert svc.list_orders(status="refunding") == []
    restored = svc.list_orders(status="credited")[0]
    assert restored["refunded_micro_cny"] == 0
    assert sweep_refunds(db, repo) == 0
    with pytest.raises(MossworkError):
        pay_original_refund(db, rid, reviewer, secret_repo=repo)
    assert wallet_summary(db, uid)["available_micro_cny"] == (10_000_000 if expired else 12_000_000)
    with db.connect() as conn:
        assert (
            conn.execute(
                "SELECT SUM(delta_micro_cny) FROM credit_ledger WHERE refund_id=?", (rid,)
            ).fetchone()[0]
            == 0
        )
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM audit_log WHERE action='credits.refund.restored'"
            ).fetchone()[0]
            == 1
        )
    assert (
        svc.request_refund(
            order["id"],
            amount_micro=10_000_000,
            reason="request again",
            actor_id=creator,
            idempotency_key="second",
        )["status"]
        == "requested"
    )
