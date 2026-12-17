"""Payment provider contract and the built-in mock channel."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol

from octop.config import FuiouConfig
from octop.infra.db.repos._base import now_ts
from octop.infra.errors import ErrorCode, MossworkError


@dataclass(frozen=True)
class PaymentIntent:
    code_url: str
    provider_txn_id: str
    client_secret: str = ""


@dataclass(frozen=True)
class WebhookEvent:
    event_id: str
    order_no: str
    amount_micro_cny: int
    currency: str
    paid: bool
    provider_txn_id: str


@dataclass(frozen=True)
class PaymentStatus:
    paid: bool
    closed: bool
    amount_micro_cny: int
    provider_txn_id: str


MOCK_CHANNELS = (
    "mock",
    "mock:wechat_native",
    "mock:wechat_h5",
    "mock:alipay_page",
    "mock:alipay_wap",
    "mock:airwallex",
    "mock:stripe",
)


class RefundPending(Exception):
    def __init__(self, receipt: str) -> None:
        self.receipt = receipt
        super().__init__("channel refund pending")


class PaymentProvider(Protocol):
    code: str

    def create_payment(self, order: Any, *, return_url: str, client_ip: str) -> PaymentIntent: ...

    def parse_webhook(
        self, headers: Mapping[str, str], body: bytes, *, secret: bytes
    ) -> WebhookEvent: ...

    def query(self, order: Any) -> PaymentStatus: ...

    def close(self, order: Any) -> None: ...

    def refund(self, order: Any, amount_micro_cny: int, refund_no: str) -> str: ...

    def query_refund(self, order: Any, refund_no: str, receipt: str) -> str: ...


def record_mock_channel_paid(db: Any, order_no: str) -> None:
    """Persist a mock-channel payment. Survives restart and is shared by every worker."""
    ts = now_ts()
    with db.transaction() as conn:
        order = conn.execute(
            "SELECT id, principal_micro_cny FROM recharge_orders WHERE order_no = ?",
            (order_no,),
        ).fetchone()
        if order is None:
            raise MossworkError(ErrorCode.NOT_FOUND, "recharge order not found")
        updated = conn.execute(
            """
            UPDATE payment_transactions
            SET channel_status = 'paid', updated_at = ?
            WHERE order_id = ? AND kind = 'payment'
            """,
            (ts, int(order["id"])),
        )
        if int(updated.rowcount or 0) == 0:
            conn.execute(
                """
                INSERT INTO payment_transactions(
                  order_id, provider, provider_txn_id, kind, amount_minor, currency,
                  status, channel_status, created_at, updated_at
                ) VALUES (?, 'mock', ?, 'payment', ?, 'CNY', 'pending', 'paid', ?, ?)
                """,
                (int(order["id"]), f"mock-{order_no}", int(order["principal_micro_cny"]), ts, ts),
            )


class MockPaymentProvider:
    code = "mock"

    def __init__(self, db: Any | None = None, code: str = "mock") -> None:
        self._db = db
        self.code = code

    def create_payment(self, order: Any, *, return_url: str, client_ip: str) -> PaymentIntent:
        del return_url, client_ip
        number = str(order["order_no"])
        return PaymentIntent(code_url=f"mock://pay/{number}", provider_txn_id=f"mock-{number}")

    def parse_webhook(
        self, headers: Mapping[str, str], body: bytes, *, secret: bytes
    ) -> WebhookEvent:
        supplied = ""
        for key, value in headers.items():
            if key.lower() == "x-mock-signature":
                supplied = value
                break
        expected = hmac.new(secret, body, hashlib.sha256).hexdigest()
        if not secret:
            raise MossworkError(
                ErrorCode.PAYMENT_SIGNATURE_INVALID,
                "mock webhook secret is not configured",
                status=401,
            )
        if not supplied or not hmac.compare_digest(supplied, expected):
            raise MossworkError(
                ErrorCode.PAYMENT_SIGNATURE_INVALID, "mock signature invalid", status=401
            )
        try:
            payload = json.loads(body.decode("utf-8"))
        except json.JSONDecodeError as exc:
            raise MossworkError(
                ErrorCode.PAYMENT_SIGNATURE_INVALID, "mock payload invalid", status=400
            ) from exc
        return WebhookEvent(
            event_id=str(payload["event_id"]),
            order_no=str(payload["order_no"]),
            amount_micro_cny=int(payload["amount_micro_cny"]),
            currency=str(payload.get("currency") or "CNY"),
            paid=bool(payload.get("paid", True)),
            provider_txn_id=str(payload.get("provider_txn_id") or payload["event_id"]),
        )

    def query(self, order: Any) -> PaymentStatus:
        """Read the persisted mock-channel status, not the webhook settlement flag."""
        if self._db is None or order is None:
            return PaymentStatus(paid=False, closed=False, amount_micro_cny=0, provider_txn_id="")
        number = str(order["order_no"])
        with self._db.connect() as conn:
            txn = conn.execute(
                """
                SELECT channel_status, amount_minor, provider_txn_id
                FROM payment_transactions
                WHERE order_id = (
                  SELECT id FROM recharge_orders WHERE order_no = ?
                ) AND kind = 'payment'
                ORDER BY id DESC LIMIT 1
                """,
                (number,),
            ).fetchone()
        if txn is None or str(txn["channel_status"] or "") != "paid":
            return PaymentStatus(
                paid=False, closed=False, amount_micro_cny=0, provider_txn_id=f"mock-{number}"
            )
        return PaymentStatus(
            paid=True,
            closed=False,
            amount_micro_cny=int(txn["amount_minor"]),
            provider_txn_id=str(txn["provider_txn_id"] or f"mock-{number}"),
        )

    def close(self, order: Any) -> None:
        del order

    def refund(self, order: Any, amount_micro_cny: int, refund_no: str) -> str:
        del order, amount_micro_cny
        return f"mock-refund-{refund_no}"

    def query_refund(self, order: Any, refund_no: str, receipt: str) -> str:
        return "paid"


def mock_enabled() -> bool:
    return os.environ.get("MOSSWORK_PAYMENT_MOCK", "").strip().lower() in {"1", "true", "yes", "on"}


def mock_secret(secret_repo: Any | None = None) -> bytes:
    """Non-empty signing secret. An empty key is never accepted."""
    if secret_repo is not None:
        stored = secret_repo.get("payment.mock.webhook_secret")
        if stored:
            return bytes(stored)
    raw = os.environ.get("MOSSWORK_PAYMENT_MOCK_SECRET", "").strip()
    if raw:
        return raw.encode()
    if not mock_enabled():
        raise MossworkError(
            ErrorCode.PAYMENT_SIGNATURE_INVALID,
            "mock payments are disabled",
            status=403,
        )
    raise MossworkError(
        ErrorCode.PAYMENT_SIGNATURE_INVALID,
        "mock webhook secret is empty",
        status=401,
    )


def provider_for(
    code: str,
    db: Any | None = None,
    secret_repo: Any | None = None,
    *,
    fuiou_config: FuiouConfig | None = None,
) -> PaymentProvider:
    from octop.infra.payments import fuiou

    if code in fuiou.METHODS:
        return fuiou.provider(code, secret_repo, fuiou_config)
    # Older orders keep their original channel for callbacks, queries and refunds.
    if code == "mock" or (mock_enabled() and code in MOCK_CHANNELS):
        return MockPaymentProvider(db, code)
    from octop.infra.payments.merchant import merchant_for

    return merchant_for(code, secret_repo)


def with_checkout(conn: Any, order: Any) -> dict[str, Any]:
    txn = conn.execute(
        "SELECT raw_json FROM payment_transactions WHERE order_id=? AND kind='payment' ORDER BY id LIMIT 1",
        (order["id"],),
    ).fetchone()
    data = json.loads(txn["raw_json"]) if txn else {}
    return {
        **dict(order),
        "checkout_id": data.get("checkout_id", ""),
        "code_url": data.get("code_url", ""),
    }
