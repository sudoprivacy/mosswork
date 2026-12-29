"""Fuiou aggregate QR payments and refunds. All monetary wire values are CNY cents."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

import httpx
from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from octop.config import (
    FuiouConfig,
    FuiouSettings,
    PaymentSettings,
    PaymentSource,
    PaymentUnavailable,
    valid_payment_url,
)
from octop.infra.errors import ErrorCode, MossworkError
from octop.infra.payments import PaymentIntent, PaymentStatus, RefundPending, WebhookEvent
from octop.infra.utils.log_redaction import redact_diagnostic

logger = logging.getLogger(__name__)
METHODS = {"fuiou_wechat": "WECHAT", "fuiou_alipay": "ALIPAY"}
CONFIG_KEY = "payment.channel.fuiou"
_HOSTS = {
    "sandbox": ("https://hlwnets-test.fuioupay.com", "https://refund-transfer-test.fuioupay.com"),
    "production": ("https://hlwnets.fuioupay.com", "https://refund-transfer.fuioupay.com"),
}


def _refund_response(data: Any, merchant: str) -> dict[str, Any]:
    """Only retain diagnostic fields, never the encrypted message or full payment data."""
    if not isinstance(data, dict):
        return {"invalid_format": True}
    details: dict[str, Any] = {}
    if "mchnt_cd" in data:
        details["merchant_match"] = data["mchnt_cd"] == merchant
    for key in (
        "resp_code",
        "resp_desc",
        "resp_msg",
        "resp_message",
        "resp_info",
        "result_code",
        "refund_st",
        "refund_st_desc",
        "refund_desc",
        "refund_msg",
        "refund_fail_reason",
        "fail_reason",
        "err_code",
        "err_code_des",
        "err_msg",
        "error_code",
        "error_msg",
        "error_desc",
    ):
        value = data.get(key)
        if isinstance(value, (str, int)):
            text = redact_diagnostic(str(value)).replace(merchant, "[redacted]")
            text = re.sub(
                r"(?i)\b(?:sign|signature|private_key|mchnt_cd|message)\s*[:=]\s*\S+",
                "[redacted]",
                text,
            )
            text = re.sub(r"\d{11,}|[A-Za-z0-9+/=_-]{48,}", "[redacted]", text)
            details[key] = " ".join(text.split())[:200]
    return details


def _invalid() -> MossworkError:
    return MossworkError(
        ErrorCode.PAYMENT_SIGNATURE_INVALID, "Invalid payment notification", status=400
    )


def _gateway_error() -> MossworkError:
    return MossworkError.localized(ErrorCode.PAYMENT_FAILED, status=502)


class FuiouRefundError(MossworkError):
    """Unconfirmed payout. A business code alone is not proof of a failed refund."""

    def __init__(self, reason: str, *, query: bool, envelope: dict[str, Any]) -> None:
        super().__init__(ErrorCode.PAYMENT_FAILED, _gateway_error().message, status=502)
        self.reason = reason
        # Only the redacted response fields used by finance, never the wire message.
        self.responses = {
            "query" if query else "submit": {
                "code": envelope.get("resp_code"),
                "description": envelope.get("resp_desc") or envelope.get("resp_msg"),
                "merchant_match": envelope.get("merchant_match"),
            }
        }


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
        field = "merchant_code"
        try:
            self.pay_type = METHODS[method]
            self.merchant = settings.merchant_code.strip()
            if not self.merchant:
                raise ValueError
            field = "public_base"
            if not valid_payment_url(settings.public_base, ("http", "https")):
                raise ValueError
            self.callback_url = (
                settings.public_base.rstrip("/") + "/api/payments/webhooks/" + method
            )
            field = "environment"
            pay_host, refund_host = _HOSTS[settings.environment]
            self.environment = settings.environment
            self.pay_host = settings.api_url or pay_host
            self.refund_host = settings.refund_url or refund_host
            field = "gateway URL"
            if not valid_payment_url(self.pay_host) or not valid_payment_url(self.refund_host):
                raise ValueError
            self.timeout = settings.timeout_ms / 1000
            field = "private_key"
            private = _key_data(settings.private_key)
            decrypt = (
                serialization.load_pem_private_key
                if private.startswith(b"-----")
                else serialization.load_der_private_key
            )
            merchant_key = decrypt(private, None)
            if not isinstance(merchant_key, rsa.RSAPrivateKey):
                raise ValueError
            field = "fuiou_public_key"
            public = _key_data(settings.fuiou_public_key)
            encrypt = (
                serialization.load_pem_public_key
                if public.startswith(b"-----")
                else serialization.load_der_public_key
            )
            gateway_key = encrypt(public)
            if not isinstance(gateway_key, rsa.RSAPublicKey):
                raise ValueError
            self.private = merchant_key
            self.public = gateway_key
        except (KeyError, ValueError, TypeError, AttributeError, UnsupportedAlgorithm) as exc:
            reason = {
                "merchant_code": "expected a non-empty merchant code",
                "public_base": "expected an HTTP or HTTPS callback base URL",
                "environment": "expected sandbox or production",
                "gateway URL": "expected HTTPS",
                "private_key": "expected an unencrypted RSA private key in PEM or Base64",
                "fuiou_public_key": "expected an RSA public key in PEM or Base64",
            }
            logger.error("Invalid Fuiou %s: %s (%s)", field, reason[field], type(exc).__name__)
            raise MossworkError.localized(ErrorCode.PAYMENT_FAILED, status=422) from None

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

    def _post(
        self,
        host: str,
        path: str,
        fields: dict[str, str],
        *,
        refund_log: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        raw = json.dumps(
            {"mchnt_cd": self.merchant, **fields}, ensure_ascii=False, separators=(",", ":")
        ).encode("gbk")
        size = (self.public.key_size + 7) // 8 - 11
        cipher = b"".join(
            self.public.encrypt(raw[i : i + size], padding.PKCS1v15())
            for i in range(0, len(raw), size)
        )
        response: httpx.Response | None = None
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
            if refund_log is None:
                response.raise_for_status()
                return self._decode(response.json())
            # A non-2xx response may still contain a Fuiou business error.
            refund_log["http_status"] = response.status_code
            envelope = response.json()
            summary = _refund_response(envelope, self.merchant)
            summary.setdefault("resp_code", None)
            refund_log["envelope"] = summary
            response.raise_for_status()
            return self._decode(envelope)
        except (httpx.HTTPError, KeyError, ValueError, TypeError, AttributeError) as exc:
            if refund_log is not None:
                refund_log["exception"] = type(exc).__name__
                logger.error("Fuiou refund failed %s", json.dumps(refund_log, ensure_ascii=False))
                summary = refund_log.get("envelope", {})
                code = summary.get("resp_code")
                # Never expose arbitrary text from an unverified envelope.
                reason = code if code in ("5019", "1006", "1013") else "unknown"
                raise FuiouRefundError(
                    reason, query="pay_order_id" not in fields, envelope=summary
                ) from None
            logger.error(
                "Fuiou %s %s failed for order %s (%s, HTTP %s)",
                self.code,
                path,
                fields.get("order_id") or fields.get("pay_order_id"),
                type(exc).__name__,
                response.status_code if response is not None else "no response",
            )
            raise _gateway_error() from None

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
        expected = {**pay, **fields}
        refund_log: dict[str, Any] = {
            "provider": self.code,
            "environment": self.environment,
            "path": path,
            **expected,
        }
        result = self._post(
            self.refund_host,
            path,
            fields if query else expected,
            refund_log=refund_log,
        )
        refund_log["result"] = _refund_response(result, self.merchant)
        mismatches = [k for k, v in expected.items() if k != "ver" and str(result.get(k, "")) != v]
        if mismatches:
            refund_log["mismatched_fields"] = mismatches
            logger.error("Fuiou refund mismatch %s", json.dumps(refund_log, ensure_ascii=False))
            raise FuiouRefundError("mismatch", query=query, envelope=refund_log["envelope"])
        state = str(result.get("refund_st", ""))
        if state == "6" or not state:
            logger.error("Fuiou refund status %s", json.dumps(refund_log, ensure_ascii=False))
        elif not query or state == "5":
            logger.info("Fuiou refund response %s", json.dumps(refund_log, ensure_ascii=False))
        return result

    def refund(self, order: Any, amount_micro_cny: int, refund_no: str) -> str:
        try:
            result = self._refund(order, refund_no, amount_micro_cny, query=False)
        except FuiouRefundError as submission:
            # An accepted refund can lose its HTTP response; recover the original id.
            try:
                result = self._refund(order, refund_no, amount_micro_cny, query=True)
            except FuiouRefundError as query_error:
                submission.responses.update(query_error.responses)
                if submission.reason == "unknown":
                    submission.reason = query_error.reason
                raise submission from query_error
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
        refund_window_days=int(settings.get("refund_window_days", "90") or "90"),
    )


def start_payment_config(source: PaymentSource) -> None:
    """Resolve files and verify RSA material off the server's startup path."""
    if source.merchant is None and source.recharge is None:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        # Offline CLI processes resolve the settings only on demand.
        return

    def load() -> None:
        try:
            settings = source.load()
            if isinstance(settings.fuiou, FuiouConfig):
                Fuiou("fuiou_wechat", settings.fuiou)
        except Exception as exc:
            logger.error("Fuiou payment initialization failed (%s)", type(exc).__name__)
            settings = PaymentSettings(PaymentUnavailable.INVALID)
        source.publish(settings)

    source.publish(PaymentSettings(PaymentUnavailable.LOADING))
    loop.run_in_executor(None, load)


def configure(repo: Any, settings: dict[str, str], file_config: FuiouSettings = None) -> None:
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
                "refund_window_days": str(config.refund_window_days),
            }
        ).encode(),
    )


def provider(method: str, repo: Any, file_config: FuiouSettings = None) -> Fuiou:
    if isinstance(file_config, PaymentUnavailable):
        raise MossworkError.localized(ErrorCode.PAYMENT_FAILED)
    try:
        if file_config is not None:
            return Fuiou(method, file_config)
        raw = repo.get(CONFIG_KEY) if repo else None
        if raw:
            return Fuiou(method, _stored_config(json.loads(raw)))
    except Exception as exc:
        logger.error("Fuiou %s initialization failed (%s)", method, type(exc).__name__)
    raise MossworkError.localized(ErrorCode.PAYMENT_FAILED)


def configured(repo: Any, file_config: FuiouSettings) -> bool:
    try:
        provider("fuiou_wechat", repo, file_config)
    except MossworkError:
        return False
    return True
