"""Fuiou aggregate QR payments and refunds. All monetary wire values are CNY cents."""

from __future__ import annotations

import base64
import json
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

import httpx
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from octop.config import FuiouConfig
from octop.infra.errors import ErrorCode, MossworkError
from octop.infra.payments import PaymentIntent, PaymentStatus, RefundPending, WebhookEvent

METHODS = {"fuiou_wechat": "WECHAT", "fuiou_alipay": "ALIPAY"}
CONFIG_KEY = "payment.channel.fuiou"
_HOSTS = {
    "sandbox": ("https://hlwnets-test.fuioupay.com", "https://refund-transfer-test.fuioupay.com"),
    "production": ("https://hlwnets.fuioupay.com", "https://refund-transfer.fuioupay.com"),
}


def _invalid() -> MossworkError:
    return MossworkError(
        ErrorCode.PAYMENT_SIGNATURE_INVALID, "Invalid payment notification", status=400
    )


def _gateway_error() -> MossworkError:
    return MossworkError(
        ErrorCode.RECHARGE_STATE_INVALID, "Fuiou could not confirm the transaction", status=502
    )


def _date(timestamp: int) -> str:
    return datetime.fromtimestamp(timestamp, UTC).strftime("%Y%m%d")


def _cents(amount: int) -> str:
    if amount <= 0 or amount % 10_000:
        raise MossworkError(
            ErrorCode.RECHARGE_STATE_INVALID, "Amount must be in whole cents", status=422
        )
    return str(amount // 10_000)


def _key_data(text: str) -> bytes:
    value = text.strip().replace("\\n", "\n").encode("ascii")
    return (
        value
        if value.startswith(b"-----BEGIN ")
        else base64.b64decode(b"".join(value.split()), validate=True)
    )


class Fuiou:
    def __init__(
        self, method: str, settings: FuiouConfig, transport: httpx.BaseTransport | None = None
    ) -> None:
        self.code = method
        self.transport = transport
        try:
            self.pay_type = METHODS[method]
            self.merchant = settings.merchant_code.strip()
            base = urlsplit(settings.public_base)
            if (
                not self.merchant
                or base.scheme != "https"
                or not base.hostname
                or base.username
                or base.password
                or base.query
                or base.fragment
            ):
                raise ValueError
            self.callback_url = (
                settings.public_base.rstrip("/") + "/api/payments/webhooks/" + method
            )
            pay_host, refund_host = _HOSTS[settings.environment]
            self.pay_host = settings.api_url or pay_host
            self.refund_host = settings.refund_url or refund_host
            self.timeout = settings.timeout_ms / 1000
            private = _key_data(settings.private_key)
            public = _key_data(settings.fuiou_public_key)
            decrypt = (
                serialization.load_pem_private_key
                if private.startswith(b"-----")
                else serialization.load_der_private_key
            )
            encrypt = (
                serialization.load_pem_public_key
                if public.startswith(b"-----")
                else serialization.load_der_public_key
            )
            merchant_key, gateway_key = decrypt(private, None), encrypt(public)
            if not isinstance(merchant_key, rsa.RSAPrivateKey) or not isinstance(
                gateway_key, rsa.RSAPublicKey
            ):
                raise ValueError
            self.private = merchant_key
            self.public = gateway_key
        except (KeyError, ValueError, TypeError, UnsupportedAlgorithm) as exc:
            raise MossworkError(
                ErrorCode.RECHARGE_STATE_INVALID, "Invalid Fuiou merchant configuration", status=422
            ) from exc

    def _decode(self, envelope: dict[str, Any]) -> dict[str, Any]:
        if (
            envelope.get("mchnt_cd", self.merchant) != self.merchant
            or envelope.get("resp_code") != "0000"
        ):
            raise ValueError("unexpected envelope")
        cipher = base64.b64decode(envelope["message"], validate=True)
        size = (self.private.key_size + 7) // 8
        if not cipher or len(cipher) % size or len(cipher) > 65536:
            raise ValueError("invalid ciphertext length")
        raw = b"".join(
            self.private.decrypt(cipher[i : i + size], padding.PKCS1v15())
            for i in range(0, len(cipher), size)
        )
        result = json.loads(raw.decode("gbk"))
        if not isinstance(result, dict) or result.get("mchnt_cd", self.merchant) != self.merchant:
            raise ValueError("invalid merchant response")
        return result

    def _post(self, host: str, path: str, fields: dict[str, str]) -> dict[str, Any]:
        raw = json.dumps(
            {"mchnt_cd": self.merchant, **fields}, ensure_ascii=False, separators=(",", ":")
        ).encode("gbk")
        size = (self.public.key_size + 7) // 8 - 11
        cipher = b"".join(
            self.public.encrypt(raw[i : i + size], padding.PKCS1v15())
            for i in range(0, len(raw), size)
        )
        try:
            with httpx.Client(
                timeout=self.timeout, transport=self.transport, follow_redirects=False
            ) as client:
                response = client.post(
                    host + path,
                    json={
                        "mchnt_cd": self.merchant,
                        "message": base64.b64encode(cipher).decode("ascii"),
                    },
                )
            response.raise_for_status()
            return self._decode(response.json())
        except (httpx.HTTPError, KeyError, ValueError, TypeError, AttributeError) as exc:
            raise _gateway_error() from exc

    def _order_fields(self, order: Any) -> dict[str, str]:
        return {
            "order_id": str(order["order_no"]),
            "order_date": _date(int(order["created_at"])),
            "appid": "",
            "openid": "",
        }

    def _order_response(self, fields: dict[str, str], result: dict[str, Any]) -> int:
        amount = str(result.get("order_amt", ""))
        if (
            result.get("order_id") != fields["order_id"]
            or result.get("order_date") != fields["order_date"]
            or result.get("order_pay_type", self.pay_type) != self.pay_type
            or not re.fullmatch(r"[0-9]{1,15}", amount)
        ):
            raise _gateway_error()
        return int(amount) * 10_000

    def create_payment(self, order: Any, *, return_url: str, client_ip: str) -> PaymentIntent:
        fields = self._order_fields(order)
        result = self._post(
            self.pay_host,
            "/aggpos/order.fuiou",
            {
                **fields,
                "ver": "1.0.0",
                "order_pay_type": self.pay_type,
                "order_amt": _cents(order["principal_micro_cny"]),
                "back_notify_url": self.callback_url,
                "goods_name": "mosswork 钱包充值",
                "goods_detail": "钱包实付本金",
            },
        )
        qr = result.get("order_info")
        if (
            self._order_response(fields, result) != order["principal_micro_cny"]
            or result.get("order_pay_type") != self.pay_type
            or not isinstance(qr, str)
            or not qr.strip()
        ):
            raise _gateway_error()
        return PaymentIntent(qr, fields["order_id"])

    def parse_webhook(
        self, headers: Mapping[str, str], body: bytes, *, secret: bytes
    ) -> WebhookEvent:
        try:
            envelope = json.loads(body)
            if envelope["mchnt_cd"] != self.merchant:
                raise ValueError
            result = self._decode(envelope)
            no = result["order_id"]
            if not isinstance(no, str) or not re.fullmatch(r"RC[0-9]{8}[A-F0-9]{8}", no):
                raise ValueError
            amount = self._order_response({"order_id": no, "order_date": no[2:10]}, result)
            state = str(result["order_st"])
            if state not in ("1", "2") or amount <= 0:
                raise ValueError
            return WebhookEvent(no + "/" + state, no, amount, "CNY", state == "1", no)
        except (
            KeyError,
            ValueError,
            TypeError,
            AttributeError,
            MossworkError,
        ) as exc:
            raise _invalid() from exc

    def query(self, order: Any) -> PaymentStatus:
        fields = self._order_fields(order)
        result = self._post(self.pay_host, "/aggpos/orderQuery.fuiou", {**fields, "ver": "1.0.1"})
        amount = self._order_response(fields, result)
        state = str(result.get("order_st", ""))
        if not state:
            raise _gateway_error()
        return PaymentStatus(state == "1", state == "2", amount, fields["order_id"])

    def close(self, order: Any) -> None:
        """Checkout expiry is local; the ledger handles a later confirmed payment."""

    def _refund(self, order: Any, refund_no: str, amount: int, *, query: bool) -> dict[str, Any]:
        fields = {
            "refund_order_id": refund_no,
            "refund_order_date": _date(order["refund_created_at"]),
            "ver": "1.0.0",
        }
        pay = {
            "pay_order_id": order["order_no"],
            "pay_order_date": _date(order["created_at"]),
            "refund_amt": _cents(amount),
        }
        path = (
            "/refund_transfer/aggposRefundQuery.fuiou"
            if query
            else "/refund_transfer/aggposRefund.fuiou"
        )
        result = self._post(self.refund_host, path, fields if query else {**fields, **pay})
        if any(str(result.get(k, "")) != v for k, v in {**pay, **fields}.items() if k != "ver"):
            raise _gateway_error()
        return result

    def refund(self, order: Any, amount_micro_cny: int, refund_no: str) -> str:
        try:
            result = self._refund(order, refund_no, amount_micro_cny, query=False)
        except MossworkError:
            # An accepted refund can lose its HTTP response; recover the original id.
            result = self._refund(order, refund_no, amount_micro_cny, query=True)
        # Record the merchant reference also for non-final responses. Poll the same refund.
        if str(result.get("refund_st")) != "5":
            raise RefundPending(refund_no)
        return refund_no

    def query_refund(self, order: Any, refund_no: str, receipt: str) -> str:
        result = self._refund(order, refund_no, order["refund_amount_micro_cny"], query=True)
        return {"5": "paid", "6": "failed"}.get(str(result.get("refund_st")), "processing")


def _stored_config(settings: dict[str, str]) -> FuiouConfig:
    # Only the local configuration file may specify key paths or gateway URLs.
    return FuiouConfig(
        merchant_code=settings.get("merchant_code", ""),
        public_base=settings.get("public_base", ""),
        private_key=settings.get("private_key", ""),
        fuiou_public_key=settings.get("fuiou_public_key", ""),
        environment=settings.get("environment", "sandbox"),
    )


def configure(repo: Any, settings: dict[str, str], file_config: FuiouConfig | None = None) -> None:
    if file_config is not None:
        raise MossworkError(
            ErrorCode.RECHARGE_STATE_INVALID,
            "Merchant managed by config.json",
            status=409,
            details={"reason": "managed_by_config_file"},
        )
    config = _stored_config(settings)
    Fuiou("fuiou_wechat", config)
    repo.put(
        CONFIG_KEY,
        json.dumps(
            {
                "merchant_code": config.merchant_code,
                "public_base": config.public_base,
                "private_key": config.private_key,
                "fuiou_public_key": config.fuiou_public_key,
                "environment": config.environment,
            }
        ).encode(),
    )


def provider(method: str, repo: Any, file_config: FuiouConfig | None = None) -> Fuiou:
    if file_config is not None:
        return Fuiou(method, file_config)
    raw = repo.get(CONFIG_KEY) if repo else None
    if not raw:
        raise MossworkError(
            ErrorCode.RECHARGE_STATE_INVALID, "Fuiou merchant is not configured", status=503
        )
    return Fuiou(method, _stored_config(json.loads(raw)))


def configured(repo: Any, file_config: FuiouConfig | None) -> bool:
    try:
        provider("fuiou_wechat", repo, file_config)
    except MossworkError:
        return False
    return True
