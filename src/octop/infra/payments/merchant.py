"""Hosted checkout integrations. Credentials are supplied by the system secret store."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal
from typing import Any
from urllib.parse import parse_qsl, quote, urlencode, urlsplit
from uuid import NAMESPACE_URL, uuid5
from zoneinfo import ZoneInfo

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from octop.infra.errors import ErrorCode, MossworkError
from octop.infra.payments import PaymentIntent, PaymentStatus, RefundPending, WebhookEvent


def invalid_signature() -> MossworkError:
    return MossworkError(
        ErrorCode.PAYMENT_SIGNATURE_INVALID, "invalid payment notification", status=400
    )


def _cents(micro: int) -> int:
    if micro <= 0 or micro % 10_000:
        raise MossworkError(
            ErrorCode.RECHARGE_STATE_INVALID,
            "amount must be a positive number of cents",
            status=422,
        )
    return micro // 10_000


def _yuan(micro: int) -> str:
    return f"{Decimal(_cents(micro)).scaleb(-2):.2f}"


def _micro(value: Any) -> int:
    return int(Decimal(str(value)) * 1_000_000)


def _fresh(value: str, *, milliseconds: bool = False) -> None:
    try:
        stamp = int(value) / (1000 if milliseconds else 1)
    except ValueError as exc:
        raise invalid_signature() from exc
    if abs(time.time() - stamp) > 300:
        raise invalid_signature()


def _verify_rsa(pub: str, signature: str, data: bytes) -> None:
    key = serialization.load_pem_public_key(pub.encode())
    if not isinstance(key, rsa.RSAPublicKey):
        raise invalid_signature()
    try:
        key.verify(
            base64.b64decode(signature, validate=True), data, padding.PKCS1v15(), hashes.SHA256()
        )
    except (InvalidSignature, ValueError) as exc:
        raise invalid_signature() from exc


def _sign(private: str, data: bytes) -> str:
    key = serialization.load_pem_private_key(private.encode(), None)
    if not isinstance(key, rsa.RSAPrivateKey):
        raise ValueError("merchant signing key must be RSA")
    return base64.b64encode(key.sign(data, padding.PKCS1v15(), hashes.SHA256())).decode()


class Merchant:
    def __init__(
        self, code: str, config: dict[str, str], transport: httpx.BaseTransport | None = None
    ) -> None:
        self.code = code
        self.config = config
        self.transport = transport

    def request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        with httpx.Client(timeout=12, transport=self.transport, follow_redirects=False) as client:
            response = client.request(method, url, **kwargs)
        if not response.is_success:
            raise MossworkError(
                ErrorCode.RECHARGE_STATE_INVALID,
                "payment service rejected request",
                status=502,
                details={"provider": self.code, "upstream_status": response.status_code},
            )
        return response

    def finish_url(self) -> str:
        return self.config["public_base"].rstrip("/") + "/wallet"

    def callback_url(self) -> str:
        return self.config["public_base"].rstrip("/") + "/api/payments/webhooks/" + self.code


class Stripe(Merchant):
    def api(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        headers = {"Authorization": "Bearer " + self.config["api_key"], **kwargs.pop("headers", {})}
        return dict(
            self.request(
                method, "https://api.stripe.com/v1" + path, headers=headers, **kwargs
            ).json()
        )

    def create_payment(self, order: Any, *, return_url: str, client_ip: str) -> PaymentIntent:
        no = order["order_no"]
        data = {
            "mode": "payment",
            "success_url": self.finish_url(),
            "cancel_url": self.finish_url(),
            "client_reference_id": no,
            "line_items[0][price_data][currency]": "cny",
            "line_items[0][price_data][unit_amount]": str(_cents(order["principal_micro_cny"])),
            "line_items[0][price_data][product_data][name]": "mosswork",
            "line_items[0][quantity]": "1",
            "payment_intent_data[metadata][order_no]": no,
        }
        result = self.api("POST", "/checkout/sessions", headers={"Idempotency-Key": no}, data=data)
        return PaymentIntent(result["url"], result["id"])

    def parse_webhook(
        self, headers: Mapping[str, str], body: bytes, *, secret: bytes
    ) -> WebhookEvent:
        parts = parse_qsl(headers.get("stripe-signature", "").replace(",", "&"))
        stamp = next((v for k, v in parts if k == "t"), "")
        _fresh(stamp)
        expected = hmac.new(
            self.config["webhook_secret"].encode(), stamp.encode() + b"." + body, hashlib.sha256
        ).hexdigest()
        if not any(k == "v1" and hmac.compare_digest(v, expected) for k, v in parts):
            raise invalid_signature()
        event = json.loads(body)
        obj = event["data"]["object"]
        paid = (
            event["type"]
            in {"checkout.session.completed", "checkout.session.async_payment_succeeded"}
            and obj.get("payment_status") == "paid"
        )
        return WebhookEvent(
            event["id"],
            obj.get("client_reference_id", ""),
            int(obj.get("amount_total") or 0) * 10000,
            str(obj.get("currency", "")).upper(),
            paid,
            obj.get("payment_intent") or obj["id"],
        )

    def query(self, order: Any) -> PaymentStatus:
        session = self.api("GET", "/checkout/sessions/" + quote(order["checkout_id"], safe=""))
        if (
            session.get("client_reference_id") != order["order_no"]
            or session.get("currency") != "cny"
        ):
            raise invalid_signature()
        return PaymentStatus(
            session["payment_status"] == "paid",
            session["status"] == "expired",
            int(session["amount_total"]) * 10000,
            session.get("payment_intent") or session["id"],
        )

    def close(self, order: Any) -> None:
        self.api("POST", "/checkout/sessions/" + quote(order["checkout_id"], safe="") + "/expire")

    def refund(self, order: Any, amount_micro_cny: int, refund_no: str) -> str:
        result = self.api(
            "POST",
            "/refunds",
            headers={"Idempotency-Key": refund_no},
            data={"payment_intent": order["payment_ref"], "amount": str(_cents(amount_micro_cny))},
        )
        if result["status"] != "succeeded":
            raise RefundPending(str(result["id"]))
        return str(result["id"])

    def query_refund(self, order: Any, refund_no: str, receipt: str) -> str:
        result = self.api("GET", "/refunds/" + quote(receipt, safe=""))
        return {"succeeded": "paid", "failed": "failed", "canceled": "failed"}.get(
            result["status"], "processing"
        )


class Airwallex(Merchant):
    def api(self, method: str, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        base = (
            "https://api.sandbox.airwallex.com"
            if self.config.get("environment", "sandbox") == "sandbox"
            else "https://api.airwallex.com"
        )
        token = self.request(
            "POST",
            base + "/api/v1/authentication/login",
            headers={"x-client-id": self.config["client_id"], "x-api-key": self.config["api_key"]},
        ).json()["token"]
        return dict(
            self.request(
                method,
                base + "/api/v1" + path,
                headers={"Authorization": "Bearer " + token},
                json=payload,
            ).json()
        )

    def create_payment(self, order: Any, *, return_url: str, client_ip: str) -> PaymentIntent:
        no = order["order_no"]
        result = self.api(
            "POST",
            "/checkout/checkout_sessions/create",
            {
                "account_id": self.config["account_id"],
                "mode": "PAYMENT",
                "request_id": str(uuid5(NAMESPACE_URL, no)),
                "currency": "CNY",
                "success_url": self.finish_url(),
                "back_url": self.finish_url(),
                "payment_intent_data": {"merchant_order_id": no},
                "line_items": [
                    {
                        "quantity": 1,
                        "price": {
                            "product": {"name": "mosswork"},
                            "currency": "CNY",
                            "pricing_model": "PER_UNIT",
                            "unit_amount": float(_yuan(order["principal_micro_cny"])),
                        },
                    }
                ],
            },
        )
        return PaymentIntent(result["url"], result["id"])

    def parse_webhook(
        self, headers: Mapping[str, str], body: bytes, *, secret: bytes
    ) -> WebhookEvent:
        stamp = headers.get("x-timestamp", "")
        _fresh(stamp, milliseconds=True)
        signature = hmac.new(
            self.config["webhook_secret"].encode(), stamp.encode() + body, hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(signature, headers.get("x-signature", "")):
            raise invalid_signature()
        event = json.loads(body)
        obj = event["data"]["object"]
        if event.get("account_id") != self.config["account_id"]:
            raise invalid_signature()
        return WebhookEvent(
            event["id"],
            obj.get("merchant_order_id", ""),
            _micro(obj.get("amount", 0)),
            obj.get("currency", ""),
            event["name"] == "payment_intent.succeeded" and obj.get("status") == "SUCCEEDED",
            obj["id"],
        )

    def query(self, order: Any) -> PaymentStatus:
        session = self.api(
            "GET", "/checkout/checkout_sessions/" + quote(order["checkout_id"], safe="")
        )
        if not session.get("payment_intent_id"):
            return PaymentStatus(False, session["status"] in {"EXPIRED", "CANCELLED"}, 0, "")
        intent = self.api(
            "GET", "/pa/payment_intents/" + quote(session["payment_intent_id"], safe="")
        )
        if intent.get("merchant_order_id") != order["order_no"] or intent["currency"] != "CNY":
            raise invalid_signature()
        return PaymentStatus(
            intent["status"] == "SUCCEEDED",
            intent["status"] == "CANCELLED",
            _micro(intent["amount"]),
            intent["id"],
        )

    def close(self, order: Any) -> None:
        self.api(
            "POST",
            "/checkout/checkout_sessions/" + quote(order["checkout_id"], safe="") + "/cancel",
            {},
        )

    def refund(self, order: Any, amount_micro_cny: int, refund_no: str) -> str:
        result = self.api(
            "POST",
            "/pa/refunds/create",
            {
                "request_id": str(uuid5(NAMESPACE_URL, refund_no)),
                "payment_intent_id": order["payment_ref"],
                "amount": float(_yuan(amount_micro_cny)),
            },
        )
        if result["status"] != "SETTLED":
            raise RefundPending(str(result["id"]))
        return str(result["id"])

    def query_refund(self, order: Any, refund_no: str, receipt: str) -> str:
        result = self.api("GET", "/pa/refunds/" + quote(receipt, safe=""))
        return {"SETTLED": "paid", "FAILED": "failed", "CANCELLED": "failed"}.get(
            result["status"], "processing"
        )


class Alipay(Merchant):
    def endpoint(self) -> str:
        return (
            "https://openapi-sandbox.dl.alipaydev.com/gateway.do"
            if self.config.get("environment", "sandbox") == "sandbox"
            else "https://openapi.alipay.com/gateway.do"
        )

    def params(self, method: str, biz: dict[str, str], **extra: str) -> dict[str, str]:
        fields = {
            "app_id": self.config["app_id"],
            "method": method,
            "format": "JSON",
            "charset": "utf-8",
            "sign_type": "RSA2",
            "timestamp": datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M:%S"),
            "version": "1.0",
            "biz_content": json.dumps(biz, ensure_ascii=False, separators=(",", ":")),
            **extra,
        }
        source = "&".join(f"{k}={v}" for k, v in sorted(fields.items()))
        fields["sign"] = _sign(self.config["private_key"], source.encode())
        return fields

    def api(self, method: str, biz: dict[str, str]) -> dict[str, Any]:
        raw = self.request("POST", self.endpoint(), data=self.params(method, biz)).content.decode(
            "utf-8"
        )
        key = method.replace(".", "_") + "_response"
        envelope = json.loads(raw)
        start = raw.index(":", raw.index(json.dumps(key))) + 1
        payload = raw[start:].lstrip()
        result, end = json.JSONDecoder().raw_decode(payload)
        _verify_rsa(self.config["public_key"], envelope["sign"], payload[:end].encode())
        if result["code"] != "10000" and result.get("sub_code") != "ACQ.TRADE_NOT_EXIST":
            raise MossworkError(
                ErrorCode.RECHARGE_STATE_INVALID, "Alipay trade operation declined", status=502
            )
        return dict(result)

    def create_payment(self, order: Any, *, return_url: str, client_ip: str) -> PaymentIntent:
        mobile = self.code == "alipay_wap"
        no = order["order_no"]
        fields = self.params(
            "alipay.trade.wap.pay" if mobile else "alipay.trade.page.pay",
            {
                "out_trade_no": no,
                "total_amount": _yuan(order["principal_micro_cny"]),
                "subject": "mosswork",
                "product_code": "QUICK_WAP_WAY" if mobile else "FAST_INSTANT_TRADE_PAY",
                "timeout_express": "15m",
            },
            notify_url=self.callback_url(),
            return_url=self.finish_url(),
        )
        return PaymentIntent(self.endpoint() + "?" + urlencode(fields), no)

    def parse_webhook(
        self, headers: Mapping[str, str], body: bytes, *, secret: bytes
    ) -> WebhookEvent:
        pairs = parse_qsl(body.decode("utf-8"), keep_blank_values=True)
        fields = dict(pairs)
        if len(fields) != len(pairs) or fields.get("sign_type") != "RSA2":
            raise invalid_signature()
        source = "&".join(
            f"{k}={v}" for k, v in sorted(fields.items()) if k not in {"sign", "sign_type"} and v
        )
        _verify_rsa(self.config["public_key"], fields["sign"], source.encode())
        if (
            fields.get("app_id") != self.config["app_id"]
            or fields.get("seller_id") != self.config["seller_id"]
        ):
            raise invalid_signature()
        return WebhookEvent(
            fields["notify_id"],
            fields["out_trade_no"],
            _micro(fields["total_amount"]),
            "CNY",
            fields["trade_status"] in {"TRADE_SUCCESS", "TRADE_FINISHED"},
            fields["trade_no"],
        )

    def query(self, order: Any) -> PaymentStatus:
        result = self.api("alipay.trade.query", {"out_trade_no": order["order_no"]})
        if result.get("out_trade_no", order["order_no"]) != order["order_no"]:
            raise invalid_signature()
        status = result.get("trade_status", "")
        return PaymentStatus(
            status in {"TRADE_SUCCESS", "TRADE_FINISHED"},
            status == "TRADE_CLOSED",
            _micro(result.get("total_amount", 0)),
            str(result.get("trade_no", "")),
        )

    def close(self, order: Any) -> None:
        self.api("alipay.trade.close", {"out_trade_no": order["order_no"]})

    def refund(self, order: Any, amount_micro_cny: int, refund_no: str) -> str:
        result = self.api(
            "alipay.trade.refund",
            {
                "out_trade_no": order["order_no"],
                "refund_amount": _yuan(amount_micro_cny),
                "out_request_no": refund_no,
            },
        )
        if result["code"] != "10000":
            raise MossworkError(ErrorCode.RECHARGE_STATE_INVALID, "refund unavailable", status=409)
        return refund_no

    def query_refund(self, order: Any, refund_no: str, receipt: str) -> str:
        result = self.api(
            "alipay.trade.fastpay.refund.query",
            {"out_trade_no": order["order_no"], "out_request_no": refund_no},
        )
        return "paid" if result.get("refund_status") == "REFUND_SUCCESS" else "processing"


class WeChat(Merchant):
    def verify(self, headers: Mapping[str, str], body: bytes) -> None:
        stamp = headers.get("wechatpay-timestamp", "")
        _fresh(stamp)
        if headers.get("wechatpay-serial") != self.config["platform_serial"]:
            raise invalid_signature()
        data = (
            stamp.encode()
            + b"\n"
            + headers.get("wechatpay-nonce", "").encode()
            + b"\n"
            + body
            + b"\n"
        )
        _verify_rsa(self.config["public_key"], headers.get("wechatpay-signature", ""), data)

    def api(self, method: str, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        nonce = secrets.token_hex(16)
        stamp = str(int(time.time()))
        body = (
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
            if payload is not None
            else b""
        )
        signature = _sign(
            self.config["private_key"],
            f"{method}\n{path}\n{stamp}\n{nonce}\n".encode() + body + b"\n",
        )
        auth = f'WECHATPAY2-SHA256-RSA2048 mchid="{self.config["mchid"]}",nonce_str="{nonce}",timestamp="{stamp}",serial_no="{self.config["merchant_serial"]}",signature="{signature}"'
        response = self.request(
            method,
            "https://api.mch.weixin.qq.com" + path,
            headers={
                "Authorization": auth,
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            content=body,
        )
        self.verify(response.headers, response.content)
        return dict(response.json()) if response.content else {}

    def create_payment(self, order: Any, *, return_url: str, client_ip: str) -> PaymentIntent:
        no = order["order_no"]
        mobile = self.code == "wechat_h5"
        payload = {
            "appid": self.config["app_id"],
            "mchid": self.config["mchid"],
            "description": "mosswork",
            "out_trade_no": no,
            "notify_url": self.callback_url(),
            "amount": {"total": _cents(order["principal_micro_cny"]), "currency": "CNY"},
        }
        if mobile:
            payload["scene_info"] = {"payer_client_ip": client_ip, "h5_info": {"type": "Wap"}}
        result = self.api("POST", "/v3/pay/transactions/" + ("h5" if mobile else "native"), payload)
        return PaymentIntent(result["h5_url" if mobile else "code_url"], no)

    def parse_webhook(
        self, headers: Mapping[str, str], body: bytes, *, secret: bytes
    ) -> WebhookEvent:
        self.verify(headers, body)
        event = json.loads(body)
        resource = event["resource"]
        if resource["algorithm"] != "AEAD_AES_256_GCM":
            raise invalid_signature()
        decoded = AESGCM(self.config["api_v3_key"].encode()).decrypt(
            resource["nonce"].encode(),
            base64.b64decode(resource["ciphertext"], validate=True),
            resource.get("associated_data", "").encode(),
        )
        tx = json.loads(decoded)
        if tx["mchid"] != self.config["mchid"] or tx["appid"] != self.config["app_id"]:
            raise invalid_signature()
        return WebhookEvent(
            event["id"],
            tx["out_trade_no"],
            int(tx["amount"]["total"]) * 10000,
            tx["amount"]["currency"],
            event["event_type"] == "TRANSACTION.SUCCESS" and tx["trade_state"] == "SUCCESS",
            tx["transaction_id"],
        )

    def query(self, order: Any) -> PaymentStatus:
        result = self.api(
            "GET",
            "/v3/pay/transactions/out-trade-no/"
            + quote(order["order_no"], safe="")
            + "?"
            + urlencode({"mchid": self.config["mchid"]}),
        )
        if (
            result["out_trade_no"] != order["order_no"]
            or result["mchid"] != self.config["mchid"]
            or result["appid"] != self.config["app_id"]
            or result["amount"]["currency"] != "CNY"
        ):
            raise invalid_signature()
        return PaymentStatus(
            result["trade_state"] == "SUCCESS",
            result["trade_state"] == "CLOSED",
            int(result["amount"]["total"]) * 10000,
            result.get("transaction_id", ""),
        )

    def close(self, order: Any) -> None:
        self.api(
            "POST",
            "/v3/pay/transactions/out-trade-no/" + quote(order["order_no"], safe="") + "/close",
            {"mchid": self.config["mchid"]},
        )

    def refund(self, order: Any, amount_micro_cny: int, refund_no: str) -> str:
        result = self.api(
            "POST",
            "/v3/refund/domestic/refunds",
            {
                "out_trade_no": order["order_no"],
                "out_refund_no": refund_no,
                "amount": {
                    "total": _cents(order["principal_micro_cny"]),
                    "refund": _cents(amount_micro_cny),
                    "currency": "CNY",
                },
            },
        )
        if result["status"] != "SUCCESS":
            result = self.api("GET", "/v3/refund/domestic/refunds/" + quote(refund_no, safe=""))
        if result["status"] != "SUCCESS":
            raise RefundPending(str(result["refund_id"]))
        return str(result["refund_id"])

    def query_refund(self, order: Any, refund_no: str, receipt: str) -> str:
        result = self.api("GET", "/v3/refund/domestic/refunds/" + quote(refund_no, safe=""))
        return {"SUCCESS": "paid", "CLOSED": "failed", "ABNORMAL": "failed"}.get(
            result["status"], "processing"
        )


METHODS: dict[str, type[Stripe] | type[WeChat] | type[Alipay] | type[Airwallex]] = {
    "stripe": Stripe,
    "airwallex": Airwallex,
    "alipay_page": Alipay,
    "alipay_wap": Alipay,
    "wechat_native": WeChat,
    "wechat_h5": WeChat,
}
FIELDS = {
    Stripe: {"api_key", "webhook_secret"},
    Airwallex: {"client_id", "api_key", "account_id", "webhook_secret"},
    Alipay: {"app_id", "seller_id", "private_key", "public_key"},
    WeChat: {
        "app_id",
        "mchid",
        "private_key",
        "public_key",
        "platform_serial",
        "merchant_serial",
        "api_v3_key",
    },
}


def configure(repo: Any, method: str, settings: dict[str, str]) -> None:
    cls = METHODS.get(method)
    if cls is None or not all(settings.get(key) for key in FIELDS[cls] | {"public_base"}):
        raise MossworkError(
            ErrorCode.RECHARGE_STATE_INVALID, "payment configuration is incomplete", status=422
        )
    base = urlsplit(settings["public_base"])
    if (
        base.scheme != "https"
        or not base.hostname
        or base.username
        or base.password
        or base.query
        or base.fragment
    ):
        raise MossworkError(ErrorCode.RECHARGE_STATE_INVALID, "invalid callback URL", status=422)
    if settings.get("environment", "sandbox") not in {"sandbox", "production"}:
        raise MossworkError(
            ErrorCode.RECHARGE_STATE_INVALID, "invalid channel environment", status=422
        )
    repo.put("payment.channel." + method, json.dumps(settings).encode())


def merchant_for(method: str, repo: Any) -> Stripe | WeChat | Alipay | Airwallex:
    cls = METHODS.get(method)
    raw = repo.get("payment.channel." + method) if repo and cls else None
    if not raw or cls is None:
        raise MossworkError(ErrorCode.RECHARGE_STATE_INVALID, "payment method disabled", status=400)
    return cls(method, json.loads(raw))
