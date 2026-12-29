from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from tests.unit.credits.test_pr2_operations import ops_db as ops_db

from octop.api.app import _install_exception_handlers
from octop.api.deps import current_user, get_server
from octop.api.routers import billing_admin, event_credits, payments_webhook
from octop.config import FuiouConfig, MossworkConfig, PaymentUnavailable, load_config
from octop.infra.credits.billing import wallet_summary
from octop.infra.credits.recharge import RechargeService
from octop.infra.db.repos.secrets import SecretRepo
from octop.infra.db.repos.users import UserRepo
from octop.infra.errors import MossworkError
from octop.infra.payments.fuiou import CONFIG_KEY, METHODS, Fuiou, provider, start_payment_config
from octop.infra.payments.webhook import pay_original_refund, sweep_refunds
from octop.infra.users.identity import User


class Gateway:
    """Independent encrypted HTTP peer. No request leaves the test process."""

    def __init__(self) -> None:
        self.bank = rsa.generate_private_key(public_exponent=65537, key_size=1024)
        self.customer = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.paid = False
        self.refunded = False
        self.closed = False
        self.order: dict[str, str] = {}
        self.refund: dict[str, str] = {}
        self.order_cents = "1234"
        self.refund_cents = "234"
        self.paths: list[str] = []
        self.timeout = 10.0
        self.public_base = "https://wallet.invalid"
        self.pay_host = "hlwnets-test.fuioupay.com"
        self.refund_host = "refund-transfer-test.fuioupay.com"

    def config(self) -> dict[str, str]:
        return {
            "merchant_code": "QA001",
            "environment": "sandbox",
            "public_base": self.public_base,
            "private_key": self.customer.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            ).decode(),
            "fuiou_public_key": base64.b64encode(
                self.bank.public_key().public_bytes(
                    serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
                )
            ).decode(),
        }

    def envelope(self, value: dict[str, str]) -> dict[str, str]:
        raw = json.dumps(value, ensure_ascii=False).encode("gbk")
        public = self.customer.public_key()
        size = public.key_size // 8 - 11
        cipher = b"".join(
            public.encrypt(raw[i : i + size], padding.PKCS1v15()) for i in range(0, len(raw), size)
        )
        return {
            "resp_code": "0000",
            "mchnt_cd": "QA001",
            "message": base64.b64encode(cipher).decode(),
        }

    def handle(self, request: httpx.Request) -> httpx.Response:
        assert request.url.scheme == "https"
        assert request.extensions["timeout"]["read"] == self.timeout
        outer = json.loads(request.content)
        assert outer["mchnt_cd"] == "QA001"
        cipher = base64.b64decode(outer["message"])
        size = self.bank.key_size // 8
        raw = b"".join(
            self.bank.decrypt(cipher[i : i + size], padding.PKCS1v15())
            for i in range(0, len(cipher), size)
        )
        fields = json.loads(raw.decode("gbk"))
        assert fields["mchnt_cd"] == "QA001"
        path = request.url.path
        self.paths.append(path)
        if path == "/aggpos/order.fuiou":
            assert request.url.host == self.pay_host
            assert fields["order_pay_type"] in ("WECHAT", "ALIPAY")
            assert fields["order_amt"] == self.order_cents and fields["ver"] == "1.0.0"
            assert fields[
                "back_notify_url"
            ] == self.public_base + "/api/payments/webhooks/fuiou_" + (
                "wechat" if fields["order_pay_type"] == "WECHAT" else "alipay"
            )
            assert (
                fields["goods_name"] == "mosswork 钱包充值"
                and fields["appid"] == fields["openid"] == ""
            )
            assert len(cipher) > size
            self.order = fields
            result = {**fields, "order_info": "https://checkout.invalid/扫码"}
        elif path == "/aggpos/orderQuery.fuiou":
            assert request.url.host == self.pay_host
            assert fields["ver"] == "1.0.1"
            assert (
                fields["order_id"] == self.order["order_id"]
                and fields["order_date"] == self.order["order_date"]
            )
            result = {**self.order, "order_st": "1" if self.paid else "2" if self.closed else "0"}
        else:
            assert request.url.host == self.refund_host
            if path == "/refund_transfer/aggposRefund.fuiou":
                assert (
                    fields["pay_order_id"] == self.order["order_id"]
                    and fields["pay_order_date"] == self.order["order_date"]
                )
                assert fields["refund_amt"] == self.refund_cents and fields["ver"] == "1.0.0"
                self.refund = fields
            else:
                assert path == "/refund_transfer/aggposRefundQuery.fuiou"
                assert (
                    fields["refund_order_date"] == self.refund["refund_order_date"]
                    and fields["refund_order_id"] == self.refund["refund_order_id"]
                )
            result = {**self.refund, "refund_st": "5" if self.refunded else "0"}
        return httpx.Response(200, json=self.envelope(result))


def test_refund_logs_both_gateway_errors_without_secrets(caplog: pytest.LogCaptureFixture) -> None:
    gateway = Gateway()
    order = {"order_no": "RC-test", "created_at": 1704067200, "refund_created_at": 1704153600}

    def respond(request: httpx.Request) -> httpx.Response:
        query = "Query" in request.url.path
        return httpx.Response(
            503 if query else 200,
            json={
                "mchnt_cd": "wrong-merchant" if query else "QA001",
                "resp_code": "TEST02" if query else "TEST01",
                "resp_desc": "未找到退款单"
                if query
                else "余额不足\r\nQA001 token=secret-test 13812345678",
                "message": "encrypted-payload",
                "sign": "private-signature",
                "private_key": "private-material",
            },
        )

    channel = Fuiou("fuiou_wechat", FuiouConfig(**gateway.config()), httpx.MockTransport(respond))
    with pytest.raises(MossworkError) as exc:
        channel.refund(order, 1_000_000, "RF-test")
    assert exc.value.status == 502
    assert "TEST02" not in exc.value.localized_message("zh")
    messages = [s for s in caplog.messages if "Fuiou refund failed" in s]
    assert len(messages) == 2
    submit, query = [json.loads(s[s.index("{") :]) for s in messages]
    for entry in (submit, query):
        assert entry["environment"] == "sandbox"
        assert entry["pay_order_id"] == "RC-test" and entry["refund_order_id"] == "RF-test"
        assert entry["pay_order_date"] == "20240101" and entry["refund_order_date"] == "20240102"
        assert entry["refund_amt"] == "100"
    assert submit["http_status"] == 200 and submit["envelope"]["merchant_match"] is True
    assert submit["envelope"]["resp_code"] == "TEST01"
    assert "余额不足" in submit["envelope"]["resp_desc"]
    assert query["http_status"] == 503 and query["envelope"]["merchant_match"] is False
    assert query["envelope"]["resp_code"] == "TEST02"
    assert query["envelope"]["resp_desc"] == "未找到退款单"
    for secret in (
        "QA001",
        "wrong-merchant",
        "secret-test",
        "13812345678",
        "encrypted-payload",
        "private-signature",
        "private-material",
    ):
        assert secret not in caplog.text


@pytest.mark.parametrize("case", ["failed", "mismatch", "timeout", "invalid_json", "no_code"])
def test_refund_query_diagnostics(case: str, caplog: pytest.LogCaptureFixture) -> None:
    gateway = Gateway()
    order = {
        "order_no": "RC-test",
        "created_at": 1704067200,
        "refund_created_at": 1704153600,
        "refund_amount_micro_cny": 1_000_000,
    }

    def respond(request: httpx.Request) -> httpx.Response:
        if case == "timeout":
            raise httpx.ReadTimeout("private upstream text")
        if case == "invalid_json":
            return httpx.Response(502, text="private upstream text")
        if case == "no_code":
            return httpx.Response(
                200, json={"resp_msg": "缺少响应码", "message": "private upstream text"}
            )
        return httpx.Response(
            200,
            json=gateway.envelope(
                {
                    "pay_order_id": "RC-test",
                    "pay_order_date": "20240101",
                    "refund_order_id": "RF-test",
                    "refund_order_date": "20240102",
                    "refund_amt": "99" if case == "mismatch" else "100",
                    "refund_st": "6",
                    "fail_reason": "退款被拒",
                    "card_no": "private upstream text",
                }
            ),
        )

    channel = Fuiou("fuiou_alipay", FuiouConfig(**gateway.config()), httpx.MockTransport(respond))
    if case == "failed":
        assert channel.query_refund(order, "RF-test", "RF-test") == "failed"
        assert "退款被拒" in caplog.text and "refund_st" in caplog.text
    else:
        with pytest.raises(MossworkError) as exc:
            channel.query_refund(order, "RF-test", "RF-test")
        assert exc.value.status == 502
        assert {
            "mismatch": "mismatched_fields",
            "timeout": "ReadTimeout",
            "invalid_json": "JSONDecodeError",
            "no_code": '"resp_code": null',
        }[case] in caplog.text
    assert "RC-test" in caplog.text and "RF-test" in caplog.text
    assert "private upstream text" not in caplog.text


@pytest.mark.parametrize(
    "submit_code,final_state",
    [("5019", "6"), ("1006", "5"), ("timeout", "5"), ("mismatch", "6")],
)
def test_original_refund_review_queries_only(
    ops_db: Any, monkeypatch: pytest.MonkeyPatch, submit_code: str, final_state: str
) -> None:
    db, requester, reviewer = ops_db
    uid = UserRepo(db).create(username="refund-review", role="external_event_user")
    gateway = Gateway()
    gateway.order_cents = gateway.refund_cents = "20"
    monkeypatch.setenv("MOSSWORK_CREDIT_ONLINE_MIN_MICRO", "10000")
    repo = SecretRepo(db)
    repo.put(CONFIG_KEY, json.dumps(gateway.config()).encode())
    service = RechargeService(db, repo)
    confirmed = False

    def respond(_transport: Any, request: httpx.Request) -> httpx.Response:
        response = gateway.handle(request)
        if request.url.path.endswith("/aggposRefund.fuiou"):
            if submit_code == "timeout":
                raise httpx.ReadTimeout("timeout")
            if submit_code == "mismatch":
                return response
            return httpx.Response(
                200,
                json={
                    "mchnt_cd": "",
                    "resp_code": submit_code,
                    "message": "do-not-store",
                    "resp_desc": "余额不足"
                    if submit_code == "5019"
                    else "同一退款流水不能重复退款！",
                },
            )
        if request.url.path.endswith("/aggposRefundQuery.fuiou"):
            if confirmed:
                return httpx.Response(
                    200, json=gateway.envelope({**gateway.refund, "refund_st": final_state})
                )
            if submit_code == "mismatch":
                return httpx.Response(
                    200,
                    json=gateway.envelope(
                        {**gateway.refund, "pay_order_id": "other", "refund_st": "5"}
                    ),
                )
            return httpx.Response(
                200,
                json={"mchnt_cd": "QA001", "resp_code": "1013", "resp_desc": "未查询到原交易！"},
            )
        return response

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", respond)
    order = service.create_online(
        user_id=uid,
        amount_micro=200_000,
        provider="fuiou_wechat",
        idempotency_key="topup",
        now=1798452180,
    )
    gateway.paid = True
    service.get_user_order(uid, order["order_no"], query=True)
    refund = service.request_refund(
        order["id"],
        amount_micro=200_000,
        reason="next day refund",
        actor_id=requester,
        idempotency_key="return",
        now=1798534315,
    )
    rid = refund["id"]
    service.approve_refund(rid, actor_id=reviewer, now=1798534316)
    assert sweep_refunds(db, repo) == 0
    if submit_code == "mismatch":
        assert sweep_refunds(db, repo) == 0
    assert gateway.refund["pay_order_date"] == "20261228"
    assert gateway.refund["refund_order_date"] == "20261229"
    assert gateway.refund["refund_order_id"] == refund["refund_no"]
    reason = "1013" if submit_code == "timeout" else submit_code
    assert service.list_refunds()[0]["review_reason"] == reason
    assert service.list_orders()[0]["refund"]["review_reason"] == reason
    assert "review_reason" not in service.list_user_orders(uid)[0]["refund"]
    assert "review_responses" not in service.list_user_orders(uid)[0]["refund"]
    if submit_code == "5019":
        evidence = service.list_refunds()[0]["review_responses"]
        assert evidence == {
            "submit": {"code": "5019", "description": "余额不足", "merchant_match": False},
            "query": {"code": "1013", "description": "未查询到原交易！", "merchant_match": True},
        }
        assert service.list_orders()[0]["refund"]["review_responses"] == evidence
    assert wallet_summary(db, uid)["available_micro_cny"] == 0
    paths = gateway.paths.copy()
    assert sweep_refunds(db, repo) == 0 and gateway.paths == paths
    retry = pay_original_refund(db, rid, reviewer, secret_repo=repo, query_only=True)
    assert retry["review_reason"] == reason
    if submit_code == "5019":
        assert retry["review_responses"] == evidence
    confirmed = True
    result = pay_original_refund(db, rid, reviewer, secret_repo=repo)
    assert result["status"] == ("failed" if final_state == "6" else "paid")
    assert sweep_refunds(db, repo) == 0
    assert service.list_refunds()[0]["review_reason"] is None
    assert wallet_summary(db, uid)["available_micro_cny"] == (200_000 if final_state == "6" else 0)
    assert gateway.paths.count("/refund_transfer/aggposRefund.fuiou") == 1
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT status FROM payment_transactions WHERE kind='refund'"
        ).fetchall()
        assert [r["status"] for r in rows] == [result["status"]]


def test_fuiou_over_24_hours_uses_confirmed_result() -> None:
    gateway = Gateway()
    gateway.order = {"order_id": "RC-test", "order_date": "20261228"}
    gateway.refund_cents = "20"
    gateway.refunded = True
    channel = Fuiou(
        "fuiou_wechat", FuiouConfig(**gateway.config()), httpx.MockTransport(gateway.handle)
    )
    order = {
        "order_no": "RC-test",
        "created_at": 1798452180,
        "refund_created_at": 1798452180 + 86401,
    }
    assert channel.refund(order, 200_000, "RF-test") == "RF-test"
    assert gateway.paths == ["/refund_transfer/aggposRefund.fuiou"]


@pytest.mark.asyncio
async def test_bad_file_never_uses_an_old_merchant_and_restart_recovers(tmp_path: Path) -> None:
    gateway = Gateway()
    cfg = gateway.config()
    path = tmp_path / "config.json"
    old_merchant = SimpleNamespace(get=lambda _: json.dumps(cfg).encode())

    async def start(base: str) -> MossworkConfig:
        path.write_text(json.dumps({"fuiou": {**cfg, "public_base": base}}), encoding="utf-8")
        config = load_config(path)
        start_payment_config(config.payment_source)
        async with asyncio.timeout(5):
            while config.fuiou is PaymentUnavailable.LOADING:
                await asyncio.sleep(0.01)
        return config

    broken = await start("http://wallet.invalid?bad=1")
    for method in METHODS:
        with pytest.raises(MossworkError) as error:
            provider(method, old_merchant, broken.fuiou)
        assert error.value.status == 503
    fixed = await start("http://wallet.invalid:8088/")
    for method in METHODS:
        channel = provider(method, old_merchant, fixed.fuiou)
        assert channel.callback_url == f"http://wallet.invalid:8088/api/payments/webhooks/{method}"
        assert channel.pay_host.startswith("https://")
        assert channel.refund_host.startswith("https://")


@pytest.mark.parametrize("method", list(METHODS))
def test_one_cent_refund_waits_for_approval_and_channel_confirmation(
    ops_db: Any, method: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    db, requester, reviewer = ops_db
    uid = UserRepo(db).create(username="payer", role="external_event_user")
    gateway = Gateway()
    gateway.order_cents = gateway.refund_cents = "1"
    monkeypatch.setenv("MOSSWORK_CREDIT_ONLINE_MIN_MICRO", "10000")
    monkeypatch.setattr(
        httpx.HTTPTransport, "handle_request", lambda _self, request: gateway.handle(request)
    )
    repo = SecretRepo(db)
    repo.put(CONFIG_KEY, json.dumps(gateway.config()).encode())
    service = RechargeService(db, repo)
    order = service.create_online(
        user_id=uid, amount_micro=10_000, provider=method, idempotency_key="one-cent"
    )
    gateway.paid = True
    assert service.get_user_order(uid, order["order_no"], query=True)["status"] == "credited"
    refund = service.request_refund(
        order["id"],
        amount_micro=10_000,
        reason="full refund",
        actor_id=requester,
        payout_method="original",
        idempotency_key="full-refund",
    )
    with pytest.raises(MossworkError) as duplicate:
        service.request_refund(
            order["id"],
            amount_micro=10_000,
            reason="second request",
            actor_id=requester,
            idempotency_key="duplicate-refund",
        )
    assert duplicate.value.details["billing_issue"] == "refund_pending"
    assert sweep_refunds(db, repo) == 0 and not gateway.refund
    service.approve_refund(refund["id"], actor_id=reviewer)
    assert service.list_orders(status="refunded") == []
    assert sweep_refunds(db, repo) == 0
    assert service.list_orders(status="refunding")[0]["refund"]["status"] == "processing"
    gateway.refunded = True
    assert sweep_refunds(db, repo) == 1
    # Older versions allowed a second full request before the first was approved.
    with db.transaction() as conn:
        conn.execute(
            """INSERT INTO credit_refunds(order_id,user_id,amount_micro_cny,payout_method,
                status,reason,refund_no,idempotency_key,requested_by,created_at)
                VALUES(?,?,10000,'original','requested','duplicate','RF-OLD','old',?,1)""",
            (order["id"], uid, requester),
        )
    assert service.list_orders(status="refunding") == []
    completed = service.list_orders(status="refunded")[0]
    assert completed["order_no"] == order["order_no"]
    assert completed["refund"]["refund_no"] == refund["refund_no"]
    assert service.list_user_orders(uid)[0]["refund"] == completed["refund"]
    assert not service.list_user_orders(reviewer)
    stale = next(r for r in service.list_refunds() if r["refund_no"] == "RF-OLD")
    assert stale["exceeds_principal"]
    assert sweep_refunds(db, repo) == 0
    assert gateway.paths.count("/refund_transfer/aggposRefund.fuiou") == 1


@pytest.mark.parametrize("method", list(METHODS))
@pytest.mark.parametrize("source", ["secret_repo", "config_file", "inline_http"])
def test_fuiou_wallet_http_flow(
    ops_db: Any, method: str, source: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db, admin, reviewer = ops_db
    uid = UserRepo(db).create(username="payer", role="external_event_user")
    gateway = Gateway()
    if source == "inline_http":
        gateway.public_base = "http://wallet.invalid:8088"
    monkeypatch.setattr(
        httpx.HTTPTransport, "handle_request", lambda _self, request: gateway.handle(request)
    )
    monkeypatch.setenv("MOSSWORK_PAYMENT_MOCK", "1")
    repo = SecretRepo(db)
    server = SimpleNamespace(
        services=SimpleNamespace(secret_repo=repo, db=db, config=MossworkConfig())
    )
    app = FastAPI()
    app.include_router(event_credits.router, prefix="/api/credits")
    app.include_router(billing_admin.router, prefix="/api/admin")
    app.include_router(payments_webhook.router, prefix="/api/payments")
    _install_exception_handlers(app)
    app.dependency_overrides[get_server] = lambda: server
    actor = User(admin, "operator", "admin", None)

    def logged_in(request: Request) -> User:
        if request.url.path.startswith("/api/credits/"):
            return User(uid, "payer", "external_event_user", None)
        return actor

    app.dependency_overrides[current_user] = logged_in
    with TestClient(app) as c:
        options = c.get("/api/credits/recharge-options").json()
        assert (
            options["providers"] == ["fuiou_wechat", "fuiou_alipay"] and not options["configured"]
        )
        svc = RechargeService(db, repo)
        for old in (
            "mock",
            "mock:wechat_native",
            "wechat_h5",
            "alipay_page",
            "airwallex",
            "stripe",
        ):
            payload = {"amount_cny": "12.34", "provider": old, "idempotency_key": old}
            assert c.post("/api/credits/recharge-orders", json=payload).status_code == 422
            with pytest.raises(MossworkError):
                svc.create_online(
                    user_id=uid, amount_micro=12340000, provider=old, idempotency_key=old
                )
        checkout = "/api/credits/recharge-orders"
        body = {"provider": method, "amount_cny": "12.34", "idempotency_key": "unconfigured"}
        assert c.post(checkout, json=body).status_code == 503
        for invalid in ("-1", "0", "0.0000001", "NaN", "1e10000"):
            assert c.post(checkout, json={**body, "amount_cny": invalid}).status_code == 422
        cfg = gateway.config()
        put = "/api/admin/payments/channels/fuiou"
        assert c.put(put, json={"settings": {**cfg, "private_key": "invalid"}}).status_code == 422
        assert repo.get(CONFIG_KEY) is None
        if source != "secret_repo":
            if source == "config_file":
                (tmp_path / "merchant.pem").write_text(cfg.pop("private_key"), encoding="utf-8")
                (tmp_path / "gateway.key").write_text(cfg.pop("fuiou_public_key"), encoding="utf-8")
                cfg.update(
                    private_key_file="merchant.pem",
                    fuiou_public_key_file=str(tmp_path / "gateway.key"),
                )
            gateway.timeout = 4.5
            gateway.pay_host = "payments.invalid"
            gateway.refund_host = "refunds.invalid"
            cfg.update(
                environment="production",
                prod_api_url="https://payments.invalid/",
                prod_refund_url="https://refunds.invalid",
            )
            config_path = tmp_path / "config.json"
            config_path.write_text(
                json.dumps(
                    {
                        "fuiou": {**cfg, "timeout_ms": 4500},
                        "recharge": {"min_amount_cny": "12.34", "order_expire_minutes": 30},
                    }
                ),
                encoding="utf-8",
            )
            server.services.config = load_config(config_path)
            assert c.put(put, json={"settings": gateway.config()}).status_code == 409
            assert repo.get(CONFIG_KEY) is None
            assert c.post(checkout, json={**body, "amount_cny": "12.33"}).status_code == 429
            assert not gateway.paths
        else:
            assert c.put(put, json={"settings": cfg}).status_code == 200
        assert c.get("/api/credits/recharge-options").json()["configured"]
        assert c.get("/api/admin/payments/channels").json()["items"] == [
            {"method": m, "configured": True} for m in METHODS
        ]
        payload = {"amount_cny": "12.34", "provider": method, "idempotency_key": "first"}
        r = c.post("/api/credits/recharge-orders", json=payload)
        assert r.status_code == 200, r.text
        order = r.json()
        assert order["expire_at"] - order["created_at"] == (
            1800 if source != "secret_repo" else 900
        )
        no = order["order_no"]
        assert order["payment"]["code_url"].endswith("/扫码")
        assert c.post("/api/credits/recharge-orders", json=payload).json() == order
        assert gateway.paths.count("/aggpos/order.fuiou") == 1
        assert c.post("/api/credits/recharge-orders/" + no + "/mock-pay").status_code == 409
        callback = "/api/payments/webhooks/" + method
        msg = {
            "order_id": no,
            "order_date": gateway.order["order_date"],
            "order_amt": "1234",
            "order_st": "1",
        }
        assert (
            c.post(
                callback, json={"resp_code": "0000", "mchnt_cd": "QA001", "message": "bad"}
            ).status_code
            == 400
        )
        assert (
            c.post(callback, json={**gateway.envelope(msg), "mchnt_cd": "other"}).status_code == 400
        )
        assert c.post(callback, json=gateway.envelope({**msg, "order_amt": "1"})).status_code == 409
        assert c.post(callback, json=gateway.envelope(msg)).status_code == 503
        assert c.get("/api/credits/summary").json()["available_micro_cny"] == 0
        gateway.paid = True
        for _ in range(2):
            r = c.post(callback, json=gateway.envelope(msg))
            assert r.status_code == 200 and r.text == "success"
        assert c.get("/api/credits/recharge-orders/" + no).json()["status"] == "credited"
        assert c.get("/api/credits/summary").json()["available_micro_cny"] == 12_340_000
        r = c.post(
            f"/api/admin/recharge-orders/{no}/refunds",
            json={
                "amount_cny": "2.34",
                "reason": "partial refund",
                "idempotency_key": "refund",
                "payout_method": "original",
            },
        )
        refund_id = r.json()["id"]
        assert r.json()["payout_method"] == "original"
        assert c.get("/api/admin/refunds").json()["items"][0]["order_no"] == no

        def progress() -> str:
            orders = c.get("/api/admin/recharge-orders", params={"q": no}).json()["items"]
            refund = orders[0]["refund"]
            assert refund["payout_method"] == "original"
            return str(refund["status"])

        def sweep() -> int:
            return sweep_refunds(db, repo, fuiou_config=server.services.config.fuiou)

        approve = f"/api/admin/refunds/{refund_id}/approve"
        assert progress() == "requested"
        assert c.post(approve).status_code == 403
        assert sweep() == 0 and not gateway.refund
        actor = User(reviewer, "reviewer", "admin", None)
        assert c.post(approve).status_code == 200
        assert progress() == "approved"
        pay = f"/api/admin/refunds/{refund_id}/pay-original"
        assert c.post(pay + "?query_only=true").status_code == 409
        assert not gateway.refund
        assert sweep() == 0
        assert progress() == "processing"
        assert c.post(pay + "?query_only=true").json()["status"] == "processing"
        assert c.post(pay).json()["status"] == "processing"
        gateway.refunded = True
        assert sweep() == 1
        assert progress() == "paid"
        assert sweep() == 0
        assert c.post(pay).json()["status"] == "paid"
        assert c.post(pay).json()["status"] == "paid"
        assert gateway.paths.count("/refund_transfer/aggposRefund.fuiou") == 1
        actor = User(admin, "operator", "admin", None)
        assert c.get("/api/credits/summary").json()["available_micro_cny"] == 10_000_000

        gateway.paid = False
        other = c.post(checkout, json={**payload, "idempotency_key": "failed"}).json()
        gateway.closed = True
        assert c.get(checkout + "/" + other["order_no"]).json()["status"] == "closed"
        gateway.closed = False
        recovered = c.post(checkout, json={**payload, "idempotency_key": "lost-notify"}).json()
        gateway.paid = True
        assert c.get(checkout + "/" + recovered["order_no"]).json()["status"] == "credited"
        assert c.get("/api/credits/summary").json()["available_micro_cny"] == 22_340_000
        if source != "secret_repo":
            from octop.infra.payments.webhook import sweep_pending

            pending = c.post(checkout, json={**payload, "idempotency_key": "sweep"}).json()
            sweep_pending(db, secret_repo=repo, fuiou_config=server.services.config.fuiou)
            assert svc.get_user_order(uid, pending["order_no"])["status"] == "credited"
            assert repo.get(CONFIG_KEY) is None
