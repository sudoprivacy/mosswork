"""Unified recharge orders and the single credit(order) gate."""

from __future__ import annotations

import json
import secrets
from contextlib import nullcontext
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

from octop.config import FuiouConfig, MossworkConfig, RechargeConfig
from octop.infra.credits.billing import (
    _insert_ledger,
    cny_to_micro,
    expire_due_grants,
    fefo_debit,
    for_update,
    format_cny,
    grant_credit,
    lock_account,
    net_balance,
    spendable_micro,
)
from octop.infra.credits.policy import (
    PAID_EXPIRES_AT,
    allow_same_actor,
    approval_threshold_micro,
    auto_credit_on_paid,
    bonus_ratio_cap_ppm,
    daily_online_cap_micro,
    deduct_used_bonus,
    online_amount_bounds,
    recharge_packages,
    writeoff_threshold_micro,
)
from octop.infra.db.pool import DatabasePool
from octop.infra.db.repos._base import now_ts
from octop.infra.errors import ErrorCode, MossworkError
from octop.infra.payments import MOCK_CHANNELS, provider_for, with_checkout
from octop.infra.payments.fuiou import METHODS as FUIOU_METHODS

_OFFLINE_METHODS = {
    "bank_transfer",
    "wechat_offline",
    "alipay_offline",
    "cash",
    "agent_on_behalf",
}


_SHANGHAI = ZoneInfo("Asia/Shanghai")

# Card face value can exceed the cash received. Keep order and refund lists
# on the same cash basis as approval, including for older pending requests.
_REFUND_LIMIT_SQL = """CASE WHEN o.channel='card' AND o.paid_amount_micro_cny < o.principal_micro_cny
    THEN o.paid_amount_micro_cny ELSE o.principal_micro_cny END"""


def _refund_limit(order: Any) -> int:
    principal = int(order["principal_micro_cny"])
    if order["channel"] == "card":
        return min(principal, int(order["paid_amount_micro_cny"]))
    return principal


def shanghai_month_bounds(month: str) -> tuple[int, int]:
    year, month_n = (int(part) for part in month.split("-"))
    start = datetime(year, month_n, 1, tzinfo=_SHANGHAI)
    if month_n == 12:
        end = datetime(year + 1, 1, 1, tzinfo=_SHANGHAI)
    else:
        end = datetime(year, month_n + 1, 1, tzinfo=_SHANGHAI)
    return int(start.timestamp()), int(end.timestamp())


def shanghai_day_start(ts: int) -> int:
    """Unix time of 00:00 on the Asia/Shanghai calendar day containing ``ts``."""
    local = datetime.fromtimestamp(ts, _SHANGHAI)
    start = local.replace(hour=0, minute=0, second=0, microsecond=0)
    return int(start.timestamp())


def order_no(now: int) -> str:
    stamp = datetime.fromtimestamp(now, UTC).strftime("%Y%m%d")
    return f"RC{stamp}{secrets.token_hex(4).upper()}"


def _audit(
    conn: Any, now: int, actor: str, action: str, target: str, payload: dict[str, Any]
) -> None:
    conn.execute(
        "INSERT INTO audit_log(ts, actor, action, target, payload) VALUES (?, ?, ?, ?, ?)",
        (now, actor, action, target, json.dumps(payload, ensure_ascii=False, sort_keys=True)),
    )


def _order_dict(row: Any) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "order_no": str(row["order_no"]),
        "user_id": int(row["user_id"]),
        "channel": str(row["channel"]),
        "method": str(row["method"]),
        "status": str(row["status"]),
        "paid_amount_micro_cny": int(row["paid_amount_micro_cny"]),
        "principal_micro_cny": int(row["principal_micro_cny"]),
        "bonus_micro_cny": int(row["bonus_micro_cny"]),
        "paid_amount_cny": format_cny(int(row["paid_amount_micro_cny"])),
        "principal_cny": format_cny(int(row["principal_micro_cny"])),
        "bonus_cny": format_cny(int(row["bonus_micro_cny"])),
        "payment_ref": row["payment_ref"],
        "currency": str(row["currency"]),
        "cost_basis_ppm": int(row["cost_basis_ppm"]),
        "refunded_micro_cny": int(row["refunded_micro_cny"]),
        "created_at": int(row["created_at"]),
        "expire_at": row["expire_at"],
    }


class RechargeService:
    def __init__(
        self,
        db: DatabasePool,
        secret_repo: Any | None = None,
        *,
        config: MossworkConfig | None = None,
    ) -> None:
        self._db = db
        self._secret_repo = secret_repo
        settings = config.payment_source.current if config else None
        self._fuiou = settings.fuiou if settings else None
        self._recharge = settings.recharge if settings else RechargeConfig()

    def _load_key(self, conn: Any, key: str) -> Any:
        return conn.execute(
            "SELECT * FROM recharge_orders WHERE idempotency_key = ?",
            (key,),
        ).fetchone()

    def _same(self, row: Any, **expected: Any) -> bool:
        for field, value in expected.items():
            current = row[field]
            if value is None:
                continue
            if str(current) != str(value):
                return False
        return True

    def create_online(
        self,
        *,
        user_id: int,
        amount_micro: int,
        provider: str,
        idempotency_key: str,
        now: int | None = None,
        client_ip: str = "",
    ) -> dict[str, Any]:
        if provider not in FUIOU_METHODS:
            raise MossworkError(
                ErrorCode.RECHARGE_STATE_INVALID, "Unsupported recharge method", status=422
            )
        gateway = provider_for(provider, self._db, self._secret_repo, fuiou_config=self._fuiou)
        if amount_micro <= 0 or amount_micro % 10000:
            raise MossworkError(
                ErrorCode.RECHARGE_STATE_INVALID, "amount must be in cents", status=422
            )
        row = self._pending_online(
            user_id=user_id,
            amount_micro=amount_micro,
            provider=provider,
            idempotency_key=idempotency_key,
            ts=now if now is not None else now_ts(),
        )
        payload = _order_dict(row)
        if row["status"] != "pending":
            return payload
        # A callback or recovery query can arrive before the checkout response.
        # The merchant order number is also the payment reference for this protocol.
        ts = now_ts()
        with self._db.transaction() as conn:
            conn.execute(
                """INSERT INTO payment_transactions(order_id,provider,provider_txn_id,kind,amount_minor,
                       currency,status,created_at,updated_at) VALUES(?,?,?,'payment',?,'CNY','pending',?,?)
                       ON CONFLICT(provider,provider_txn_id,kind) DO NOTHING""",
                (row["id"], provider, row["order_no"], amount_micro, ts, ts),
            )
            payment = with_checkout(conn, row)
        if not payment["code_url"]:
            intent = gateway.create_payment(row, return_url="", client_ip=client_ip)
            payment = {"checkout_id": intent.provider_txn_id, "code_url": intent.code_url}
            with self._db.transaction() as conn:
                conn.execute(
                    """UPDATE payment_transactions SET raw_json=?,updated_at=?
                             WHERE order_id=? AND kind='payment'""",
                    (json.dumps(payment), now_ts(), row["id"]),
                )
        payload["payment"] = {
            "provider": provider,
            "order_no": row["order_no"],
            "code_url": payment.get("code_url", ""),
        }
        return payload

    def _pending_online(
        self, *, user_id: int, amount_micro: int, provider: str, idempotency_key: str, ts: int
    ) -> dict[str, Any]:
        with self._db.transaction() as conn:
            lock_account(conn, user_id, ts, self._db.dialect)
            prior = self._load_key(conn, idempotency_key)
            if prior is not None:
                if not self._same(
                    prior,
                    user_id=user_id,
                    principal_micro_cny=amount_micro,
                    method=provider,
                    channel="online",
                ):
                    raise MossworkError(
                        ErrorCode.IDEMPOTENCY_CONFLICT, "idempotency conflict", status=409
                    )
                return dict(prior)
            low, high = online_amount_bounds(conn)
            if self._recharge.min_amount_cny is not None:
                low = cny_to_micro(self._recharge.min_amount_cny)
            if amount_micro < low or amount_micro > high:
                raise MossworkError(
                    ErrorCode.RECHARGE_LIMIT_EXCEEDED,
                    "recharge amount out of range",
                    status=429,
                    details={
                        "billing_issue": "amount_range",
                        "low_cny": format_cny(low),
                        "high_cny": format_cny(high),
                    },
                )
            day_start = shanghai_day_start(ts)
            spent = conn.execute(
                """
                SELECT COALESCE(SUM(principal_micro_cny), 0) AS total
                FROM recharge_orders
                WHERE user_id = ? AND channel = 'online' AND status NOT IN ('voided', 'closed')
                  AND created_at >= ?
                """,
                (user_id, day_start),
            ).fetchone()
            daily_cap = daily_online_cap_micro(conn)
            if int(spent["total"]) + amount_micro > daily_cap:
                raise MossworkError(
                    ErrorCode.RECHARGE_LIMIT_EXCEEDED,
                    "daily recharge cap",
                    status=429,
                    details={
                        "billing_issue": "daily_cap",
                        "remaining_cny": format_cny(max(0, daily_cap - int(spent["total"]))),
                    },
                )
            account = conn.execute(
                "SELECT status FROM credit_accounts WHERE user_id = ?",
                (user_id,),
            ).fetchone()
            if account is not None and str(account["status"]) == "frozen":
                raise MossworkError(ErrorCode.CREDIT_ACCOUNT_FROZEN, "credit account frozen")
            bonus, bonus_days = _package_bonus(conn, amount_micro)
            number = order_no(ts)
            conn.execute(
                """
                INSERT INTO recharge_orders(
                  order_no, user_id, channel, method, trigger, currency,
                  paid_amount_micro_cny, principal_micro_cny, bonus_micro_cny, bonus_valid_days,
                  status, idempotency_key, created_by, expire_at, created_at, updated_at
                ) VALUES (?, ?, 'online', ?, 'manual', 'CNY', ?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?)
                """,
                (
                    number,
                    user_id,
                    provider,
                    amount_micro,
                    amount_micro,
                    bonus,
                    bonus_days,
                    idempotency_key,
                    user_id,
                    ts + self._recharge.order_expire_minutes * 60,
                    ts,
                    ts,
                ),
            )
            row = conn.execute(
                "SELECT * FROM recharge_orders WHERE order_no = ?", (number,)
            ).fetchone()
            return dict(row)

    def create_offline(
        self,
        *,
        user_id: int,
        principal_micro: int,
        paid_micro: int,
        method: str,
        payment_ref: str,
        payer_name: str,
        proof_file_ids: list[str],
        idempotency_key: str,
        actor_id: int,
        bonus_micro: int = 0,
        bonus_valid_days: int = 365,
        note: str = "",
        now: int | None = None,
    ) -> dict[str, Any]:
        ts = now if now is not None else now_ts()
        if method not in _OFFLINE_METHODS:
            raise MossworkError(
                ErrorCode.RECHARGE_STATE_INVALID, "unknown offline method", status=400
            )
        if not payment_ref.strip() or not payer_name.strip() or not proof_file_ids:
            raise MossworkError(
                ErrorCode.RECHARGE_STATE_INVALID,
                "payment proof is required",
                status=400,
                details={"billing_issue": "payment_proof_required"},
            )
        if principal_micro <= 0 or paid_micro < 0 or bonus_micro < 0:
            raise MossworkError(
                ErrorCode.RECHARGE_STATE_INVALID, "invalid recharge amount", status=400
            )
        with self._db.transaction() as conn:
            prior = self._load_key(conn, idempotency_key)
            if prior is not None:
                if not self._same(
                    prior,
                    user_id=user_id,
                    channel="offline",
                    method=method,
                    principal_micro_cny=principal_micro,
                    paid_amount_micro_cny=paid_micro,
                    bonus_micro_cny=bonus_micro,
                    bonus_valid_days=bonus_valid_days,
                    payment_ref=payment_ref,
                ):
                    raise MossworkError(
                        ErrorCode.IDEMPOTENCY_CONFLICT, "idempotency conflict", status=409
                    )
                return _order_dict(prior)
            taken = conn.execute(
                "SELECT id FROM recharge_orders WHERE payment_ref = ?",
                (payment_ref,),
            ).fetchone()
            if taken is not None:
                raise MossworkError(
                    ErrorCode.PAYMENT_REF_DUPLICATE, "payment reference already used", status=409
                )
            number = order_no(ts)
            conn.execute(
                """
                INSERT INTO recharge_orders(
                  order_no, user_id, channel, method, currency,
                  paid_amount_micro_cny, principal_micro_cny, bonus_micro_cny, bonus_valid_days,
                  status, payment_ref, payer_name, proof_file_ids_json, idempotency_key,
                  note, created_by, created_at, updated_at
                ) VALUES (?, ?, 'offline', ?, 'CNY', ?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    number,
                    user_id,
                    method,
                    paid_micro,
                    principal_micro,
                    bonus_micro,
                    bonus_valid_days,
                    payment_ref,
                    payer_name,
                    json.dumps(proof_file_ids),
                    idempotency_key,
                    note,
                    actor_id,
                    ts,
                    ts,
                ),
            )
            row = conn.execute(
                "SELECT * FROM recharge_orders WHERE order_no = ?", (number,)
            ).fetchone()
            _audit(conn, ts, str(actor_id), "credits.recharge.create", number, {"user_id": user_id})
        return _order_dict(row)

    def confirm_paid(
        self,
        order_id: int,
        *,
        actor_id: int,
        payment_ref: str | None = None,
        now: int | None = None,
    ) -> dict[str, Any]:
        ts = now if now is not None else now_ts()
        approval_id: int | None = None
        with self._db.transaction() as conn:
            order = conn.execute(
                "SELECT * FROM recharge_orders WHERE id = ?", (order_id,)
            ).fetchone()
            if order is None:
                raise MossworkError(ErrorCode.NOT_FOUND, "recharge order not found")
            if str(order["status"]) == "credited":
                return _order_dict(order)
            if str(order["status"]) != "pending":
                raise MossworkError(
                    ErrorCode.RECHARGE_STATE_INVALID,
                    "order is not pending",
                    status=409,
                    details={"billing_issue": "order_not_pending"},
                )
            ref = payment_ref or order["payment_ref"]
            if not ref:
                raise MossworkError(
                    ErrorCode.RECHARGE_STATE_INVALID, "payment reference is required", status=400
                )
            if order["channel"] in {"online", "corporate_batch"}:
                raise MossworkError(
                    ErrorCode.RECHARGE_STATE_INVALID, "wrong confirmation path", status=409
                )
            needs_second = _needs_second_actor(conn, order)
            creator = order["created_by"]
            if (
                needs_second
                and not allow_same_actor(conn)
                and creator is not None
                and int(creator) == actor_id
            ):
                existing = conn.execute(
                    """
                    SELECT id FROM credit_approval_requests
                    WHERE kind = 'recharge_confirm' AND target_type = 'recharge_order'
                      AND target_id = ? AND status = 'pending'
                    """,
                    (order_id,),
                ).fetchone()
                if existing is not None:
                    approval_id = int(existing["id"])
                else:
                    approval = conn.execute(
                        """
                        INSERT INTO credit_approval_requests(
                          kind, target_type, target_id, status, requested_by, payload_json, created_at
                        ) VALUES ('recharge_confirm', 'recharge_order', ?, 'pending', ?, ?, ?)
                        RETURNING id
                        """,
                        (
                            order_id,
                            actor_id,
                            json.dumps(
                                {"kind": "recharge", "order_id": order_id}, ensure_ascii=False
                            ),
                            ts,
                        ),
                    ).fetchone()
                    approval_id = int(approval["id"])
                _audit(
                    conn,
                    ts,
                    str(actor_id),
                    "credits.approval.pending",
                    str(order_id),
                    {"approval_id": approval_id},
                )
            else:
                conn.execute(
                    """
                    UPDATE recharge_orders
                    SET status = 'paid', payment_ref = ?, paid_confirmed_by = ?, paid_at = ?, updated_at = ?
                    WHERE id = ? AND status = 'pending'
                    """,
                    (ref, actor_id, ts, ts, order_id),
                )
                conn.execute(
                    """
                    UPDATE credit_approval_requests
                    SET status = 'approved', resolved_by = ?, resolved_at = ?
                    WHERE kind = 'recharge_confirm' AND target_type = 'recharge_order'
                      AND target_id = ? AND status = 'pending' AND requested_by <> ?
                    """,
                    (actor_id, ts, order_id, actor_id),
                )
                if auto_credit_on_paid(conn):
                    return self.credit(order_id, actor=str(actor_id), now=ts, conn=conn)
                row = conn.execute(
                    "SELECT * FROM recharge_orders WHERE id = ?", (order_id,)
                ).fetchone()
                return _order_dict(row)
        raise MossworkError(
            ErrorCode.APPROVAL_REQUIRED,
            "second approver required",
            status=202,
            details={"approval_id": approval_id},
        )

    def credit(
        self, order_id: int, *, actor: str, now: int | None = None, conn: Any | None = None
    ) -> dict[str, Any]:
        """The only function that posts a paid or bonus grant for a recharge order."""
        ts = now if now is not None else now_ts()
        if conn is not None:
            return self._credit_locked(conn, order_id, actor, ts)
        with self._db.transaction() as owned:
            return self._credit_locked(owned, order_id, actor, ts)

    def _credit_locked(self, conn: Any, order_id: int, actor: str, ts: int) -> dict[str, Any]:
        order = conn.execute("SELECT * FROM recharge_orders WHERE id = ?", (order_id,)).fetchone()
        if order is None:
            raise MossworkError(ErrorCode.NOT_FOUND, "recharge order not found")
        if str(order["status"]) == "credited":
            return _order_dict(order)
        if str(order["status"]) != "paid":
            raise MossworkError(ErrorCode.RECHARGE_STATE_INVALID, "order is not paid", status=409)
        updated = conn.execute(
            """
                UPDATE recharge_orders
                SET status = 'credited', credited_at = ?, updated_at = ?
                WHERE id = ? AND status = 'paid'
                """,
            (ts, ts, order_id),
        )
        if updated.rowcount != 1:
            row = conn.execute("SELECT * FROM recharge_orders WHERE id = ?", (order_id,)).fetchone()
            return _order_dict(row)
        user_id = int(order["user_id"])
        lock_account(conn, user_id, ts, self._db.dialect)
        gift = int(order["paid_amount_micro_cny"]) == 0 and str(order["channel"]) == "card"
        meta = {"channel": str(order["channel"]), "order_no": str(order["order_no"])}
        if not gift:
            grant_credit(
                conn,
                user_id=user_id,
                amount=int(order["principal_micro_cny"]),
                expires_at=PAID_EXPIRES_AT,
                source="prepaid_card" if str(order["channel"]) == "card" else "topup",
                kind="topup",
                now=ts,
                meta=meta,
                bucket="paid",
                refundable=1,
                recharge_order_id=order_id,
                cost_basis_ppm=int(order["cost_basis_ppm"]),
                dialect=self._db.dialect,
            )
        bonus = int(order["bonus_micro_cny"])
        if bonus > 0 or gift:
            amount = bonus + (int(order["principal_micro_cny"]) if gift else 0)
            days = int(order["bonus_valid_days"] or 365)
            grant_credit(
                conn,
                user_id=user_id,
                amount=amount,
                expires_at=ts + days * 86400,
                source="card_bonus" if str(order["channel"]) == "card" else "topup_bonus",
                kind="bonus",
                now=ts,
                meta=meta,
                bucket="bonus",
                recharge_order_id=order_id,
                dialect=self._db.dialect,
            )
        _audit(conn, ts, actor, "credits.recharge.credit", str(order["order_no"]), meta)
        row = conn.execute("SELECT * FROM recharge_orders WHERE id = ?", (order_id,)).fetchone()
        return _order_dict(row)

    def void(self, order_id: int, *, actor_id: int, now: int | None = None) -> dict[str, Any]:
        ts = now if now is not None else now_ts()
        with self._db.transaction() as conn:
            updated = conn.execute(
                """
                UPDATE recharge_orders
                SET status = 'voided', voided_at = ?, updated_at = ?
                WHERE id = ? AND status IN ('pending', 'paid')
                """,
                (ts, ts, order_id),
            )
            if updated.rowcount != 1:
                raise MossworkError(
                    ErrorCode.RECHARGE_STATE_INVALID,
                    "order cannot be voided",
                    status=409,
                    details={"billing_issue": "cannot_void"},
                )
            _audit(conn, ts, str(actor_id), "credits.recharge.void", str(order_id), {})
            row = conn.execute("SELECT * FROM recharge_orders WHERE id = ?", (order_id,)).fetchone()
        return _order_dict(row)

    def reverse(
        self, order_id: int, *, actor_id: int, reason: str, now: int | None = None
    ) -> dict[str, Any]:
        """Book a no-payout reversal against the order's remaining paid principal."""
        ts = now if now is not None else now_ts()
        if len(reason.strip()) < 5:
            raise MossworkError(ErrorCode.RECHARGE_STATE_INVALID, "reason is required", status=400)
        with self._db.transaction() as conn:
            order = conn.execute(
                "SELECT * FROM recharge_orders WHERE id = ?" + for_update(self._db.dialect),
                (order_id,),
            ).fetchone()
            if order is None:
                raise MossworkError(ErrorCode.NOT_FOUND, "recharge order not found")
            pending = conn.execute(
                """SELECT id,status,refund_no FROM credit_refunds WHERE order_id=?
                        AND payout_method='reversal' AND status='requested' ORDER BY id LIMIT 1""",
                (order_id,),
            ).fetchone()
            if pending is not None:
                return dict(pending)
            amount = self.refundable(conn, order)
            if amount <= 0:
                raise MossworkError(
                    ErrorCode.REFUND_EXCEEDS_REFUNDABLE,
                    "nothing to reverse",
                    status=409,
                    details={"billing_issue": "no_reversible_principal"},
                )
            return self.request_refund(
                order_id,
                amount_micro=amount,
                reason=reason,
                actor_id=actor_id,
                idempotency_key=f"reverse-{order_id}-{secrets.token_hex(8)}",
                payout_method="reversal",
                identity_verified=True,
                payee_name="reversal",
                now=ts,
                transaction=conn,
            )

    def refundable(self, conn: Any, order: Any) -> int:
        grant = conn.execute(
            """
            SELECT initial_micro_cny, remaining_micro_cny
            FROM credit_grants
            WHERE recharge_order_id = ? AND bucket = 'paid'
            """,
            (int(order["id"]),),
        ).fetchone()
        if grant is None:
            return 0
        remaining = int(grant["remaining_micro_cny"])
        limit = _refund_limit(order)
        refunded = int(order["refunded_micro_cny"])
        face = int(grant["initial_micro_cny"])
        if limit <= refunded or face <= 0:
            return 0
        _available, _status, reserved, debt = spendable_micro(conn, int(order["user_id"]))
        room = remaining - reserved - debt
        # Convert unused face value back to cash without rounding up.
        returned_face = refunded * face // limit
        return max(0, min(limit, (returned_face + room) * limit // face) - refunded)

    def refund_policy(self, order: Any, *, now: int | None = None) -> dict[str, Any]:
        if order["channel"] != "online":
            return {"original_available": False, "reason": "refund_channel"}
        if str(order["method"]) not in FUIOU_METHODS or not isinstance(self._fuiou, FuiouConfig):
            return {"original_available": True}
        window = int(self._fuiou.refund_window_days)
        deadline = int(order["created_at"]) + window * 86400
        return {
            "original_available": (now if now is not None else now_ts()) <= deadline,
            "refund_deadline": deadline,
            "refund_window_days": window,
        }

    def _validate_payout(
        self,
        order: Any,
        method: str,
        amount: int,
        *,
        identity_verified: bool = False,
        payee_name: str = "",
        now: int | None = None,
    ) -> None:
        if amount <= 0 or method not in {"original", "offline", "reversal"}:
            raise MossworkError(
                ErrorCode.RECHARGE_STATE_INVALID,
                "invalid refund",
                status=422,
                details={"billing_issue": "invalid_refund"},
            )
        if method == "original":
            if order["channel"] != "online":
                raise MossworkError(
                    ErrorCode.RECHARGE_STATE_INVALID,
                    "online order required",
                    status=409,
                    details={"billing_issue": "refund_channel"},
                )
            if amount % 10_000:
                raise MossworkError(
                    ErrorCode.RECHARGE_STATE_INVALID,
                    "whole cents required",
                    status=422,
                    details={"billing_issue": "refund_cents"},
                )
            policy = self.refund_policy(order, now=now)
            if not policy.get("original_available", True):
                raise MossworkError(
                    ErrorCode.RECHARGE_STATE_INVALID,
                    "original refund window has expired",
                    status=409,
                    details={
                        "billing_issue": "refund_window_expired",
                        **policy,
                        "suggested_payout_method": "offline",
                    },
                )
        elif method == "offline" and (not identity_verified or not payee_name.strip()):
            raise MossworkError(
                ErrorCode.RECHARGE_STATE_INVALID,
                "identity verification is required for offline refunds",
                status=422,
                details={"billing_issue": "identity_verification_required"},
            )

    def request_refund(
        self,
        order_id: int,
        *,
        amount_micro: int,
        reason: str,
        actor_id: int,
        idempotency_key: str,
        payout_method: str | None = None,
        identity_verified: bool = False,
        payee_name: str = "",
        now: int | None = None,
        transaction: Any | None = None,
    ) -> dict[str, Any]:
        ts = now if now is not None else now_ts()
        if len(reason.strip()) < 5:
            raise MossworkError(ErrorCode.RECHARGE_STATE_INVALID, "reason is required", status=400)
        with self._db.transaction() if transaction is None else nullcontext(transaction) as conn:
            order = conn.execute(
                "SELECT * FROM recharge_orders WHERE id = ?" + for_update(self._db.dialect),
                (order_id,),
            ).fetchone()
            if order is None:
                raise MossworkError(ErrorCode.NOT_FOUND, "recharge order not found")
            if payout_method is None:
                payout_method = "original" if order["channel"] == "online" else "offline"
            self._validate_payout(
                order,
                payout_method,
                amount_micro,
                identity_verified=identity_verified,
                payee_name=payee_name,
                now=ts,
            )
            prior = conn.execute(
                "SELECT * FROM credit_refunds WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            if prior is not None:
                if (
                    int(prior["order_id"]) != order_id
                    or int(prior["amount_micro_cny"]) != amount_micro
                    or prior["payout_method"] != payout_method
                ):
                    raise MossworkError(
                        ErrorCode.IDEMPOTENCY_CONFLICT, "idempotency conflict", status=409
                    )
                return {
                    "id": int(prior["id"]),
                    "status": str(prior["status"]),
                    "refund_no": str(prior["refund_no"]),
                    "payout_method": str(prior["payout_method"]),
                }
            if str(order["status"]) not in {
                "credited",
                "partially_refunded",
                "refunding",
            }:
                raise MossworkError(
                    ErrorCode.RECHARGE_STATE_INVALID,
                    "order is not refundable",
                    status=409,
                    details={"billing_issue": "not_refundable"},
                )
            allowed = self.refundable(conn, order)
            pending = conn.execute(
                "SELECT COALESCE(SUM(amount_micro_cny), 0) FROM credit_refunds "
                "WHERE order_id=? AND status='requested'",
                (order_id,),
            ).fetchone()
            if amount_micro <= allowed and amount_micro + int(pending[0]) > allowed:
                raise MossworkError(
                    ErrorCode.RECHARGE_STATE_INVALID,
                    "pending refund exceeds available principal",
                    status=409,
                    details={"billing_issue": "refund_pending"},
                )
            if amount_micro > allowed:
                raise MossworkError(
                    ErrorCode.REFUND_EXCEEDS_REFUNDABLE,
                    "refund exceeds refundable principal",
                    status=409,
                    details={
                        "billing_issue": "refundable_limit",
                        "refundable_micro_cny": allowed,
                        "refundable_cny": format_cny(allowed),
                    },
                )
            number = f"RF{order_no(ts)[2:]}"
            conn.execute(
                """
                INSERT INTO credit_refunds(
                  order_id, user_id, amount_micro_cny, payout_method, status, reason,
                  refund_no, idempotency_key, requested_by, identity_verified, payee_name, created_at
                ) VALUES (?, ?, ?, ?, 'requested', ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    order_id,
                    int(order["user_id"]),
                    amount_micro,
                    payout_method,
                    reason,
                    number,
                    idempotency_key,
                    actor_id,
                    1 if identity_verified else 0,
                    payee_name,
                    ts,
                ),
            )
            conn.execute(
                "UPDATE recharge_orders SET status = 'refunding', updated_at = ? WHERE id = ?",
                (ts, order_id),
            )
            refund = conn.execute(
                "SELECT * FROM credit_refunds WHERE refund_no = ?",
                (number,),
            ).fetchone()
        return {
            "id": int(refund["id"]),
            "status": "requested",
            "refund_no": str(refund["refund_no"]),
            "payout_method": payout_method,
            "refundable_micro_cny": allowed,
        }

    @staticmethod
    def _refresh_refund_status(conn: Any, order_id: int, ts: int) -> str:
        row = conn.execute(
            f"""UPDATE recharge_orders AS o SET status = CASE
                   WHEN refunded_micro_cny >= {_REFUND_LIMIT_SQL} THEN 'refunded'
                   WHEN EXISTS (SELECT 1 FROM credit_refunds WHERE order_id=? AND status='requested')
                       THEN 'refunding'
                   WHEN refunded_micro_cny > 0 THEN 'partially_refunded'
                   ELSE 'credited' END, updated_at=?
               WHERE id=? RETURNING status""",
            (order_id, ts, order_id),
        ).fetchone()
        return str(row["status"])

    def approve_refund(
        self, refund_id: int, *, actor_id: int, now: int | None = None
    ) -> dict[str, Any]:
        ts = now if now is not None else now_ts()
        with self._db.transaction() as conn:
            refund = conn.execute(
                "SELECT * FROM credit_refunds WHERE id = ?" + for_update(self._db.dialect),
                (refund_id,),
            ).fetchone()
            if refund is None:
                raise MossworkError(ErrorCode.NOT_FOUND, "refund not found")
            if str(refund["status"]) in {"approved", "paid"}:
                return {
                    "id": refund_id,
                    "status": str(refund["status"]),
                    "refund_no": str(refund["refund_no"]),
                }
            if str(refund["status"]) != "requested":
                raise MossworkError(
                    ErrorCode.RECHARGE_STATE_INVALID,
                    "refund cannot be approved",
                    status=409,
                    details={"billing_issue": "refund_reviewed"},
                )
            if refund["requested_by"] is not None and int(refund["requested_by"]) == actor_id:
                raise MossworkError(
                    ErrorCode.FORBIDDEN,
                    "approver must differ from requester",
                    status=403,
                    details={"billing_issue": "self_review"},
                )
            order = conn.execute(
                "SELECT * FROM recharge_orders WHERE id = ?" + for_update(self._db.dialect),
                (int(refund["order_id"]),),
            ).fetchone()
            amount = int(refund["amount_micro_cny"])
            self._validate_payout(
                order,
                refund["payout_method"],
                amount,
                identity_verified=bool(refund["identity_verified"]),
                payee_name=str(refund["payee_name"] or ""),
                now=ts,
            )
            user_id = int(order["user_id"])
            lock_account(conn, user_id, ts, self._db.dialect)
            allowed = self.refundable(conn, order)
            if amount > allowed:
                raise MossworkError(
                    ErrorCode.REFUND_EXCEEDS_REFUNDABLE,
                    "refund exceeds refundable principal",
                    status=409,
                    details={
                        "billing_issue": "refundable_limit",
                        "refundable_micro_cny": allowed,
                        "refundable_cny": format_cny(allowed),
                    },
                )
            debt = conn.execute(
                "SELECT debt_micro_cny FROM credit_accounts WHERE user_id = ?",
                (user_id,),
            ).fetchone()
            repay = min(amount, int(debt["debt_micro_cny"])) if debt is not None else 0
            cash = amount - repay
            if repay:
                fefo_debit(
                    conn,
                    user_id=user_id,
                    amount=repay,
                    kind="refund",
                    now=ts,
                    bucket="paid",
                    refund_id=refund_id,
                    recharge_order_id=int(order["id"]),
                    dialect=self._db.dialect,
                    meta={"reason": "debt_before_refund", "order_id": int(order["id"])},
                )
                conn.execute(
                    "UPDATE credit_accounts SET debt_micro_cny = debt_micro_cny - ?, updated_at = ? WHERE user_id = ?",
                    (repay, ts, user_id),
                )
                _insert_ledger(
                    conn,
                    user_id=user_id,
                    grant_id=None,
                    campaign_id=None,
                    usage_log_id=None,
                    kind="debt_repay",
                    delta=repay,
                    balance_after=net_balance(conn, user_id),
                    model_ref=None,
                    pricing_id=None,
                    meta={"reason": "refund_debt", "order_id": int(order["id"])},
                    refund_id=refund_id,
                    recharge_order_id=int(order["id"]),
                    now=ts,
                )
            if cash:
                fefo_debit(
                    conn,
                    user_id=user_id,
                    amount=cash,
                    kind="refund",
                    now=ts,
                    bucket="paid",
                    refund_id=refund_id,
                    recharge_order_id=int(order["id"]),
                    dialect=self._db.dialect,
                    meta={"reason": "refund", "order_id": int(order["id"]), "refund_id": refund_id},
                )
            limit = _refund_limit(order)
            face = int(order["principal_micro_cny"])
            if face > limit:
                # Only cash is a refund. Record the discount separately so that
                # splitting a return cannot increase the value left in the wallet.
                prior = int(order["refunded_micro_cny"])
                discount = (prior + amount) * face // limit - prior * face // limit - amount
                fefo_debit(
                    conn,
                    user_id=user_id,
                    amount=discount,
                    kind="adjust",
                    now=ts,
                    bucket="paid",
                    refund_id=refund_id,
                    recharge_order_id=int(order["id"]),
                    dialect=self._db.dialect,
                    meta={"reason": "refund_card_discount"},
                )
            claw = _clawback_bonus(conn, order, amount, ts, self._db.dialect, refund_id)
            conn.execute(
                "UPDATE recharge_orders SET refunded_micro_cny=refunded_micro_cny+? WHERE id=?",
                (amount, order["id"]),
            )
            conn.execute(
                """
                UPDATE credit_refunds
                SET status = 'approved', approved_by = ?, approved_at = ?, bonus_clawback_micro_cny = ?
                WHERE id = ?
                """,
                (actor_id, ts, claw, refund_id),
            )
            status = self._refresh_refund_status(conn, order["id"], ts)
            conn.execute(
                """UPDATE credit_refunds SET invoice_reversal=1 WHERE id=? AND EXISTS (
                SELECT 1 FROM credit_invoice_requests WHERE order_id=? AND status IN ('issued','mailed'))""",
                (refund_id, order["id"]),
            )
            _audit(
                conn,
                ts,
                str(actor_id),
                "credits.refund.approve",
                str(refund["refund_no"]),
                {"amount": amount},
            )
        return {
            "id": refund_id,
            "status": "approved",
            "order_status": status,
            "refundable_was": allowed,
        }

    def fail_original_refund(self, conn: Any, refund: Any, actor_id: int, ts: int) -> None:
        """Reverse the approval debit once, within the channel confirmation transaction."""
        rid, oid, uid = refund["id"], refund["order_id"], refund["user_id"]
        changed = conn.execute(
            """UPDATE credit_refunds SET status='failed', invoice_reversal=0
               WHERE id=? AND status='processing' AND payout_method='original'""",
            (rid,),
        )
        if not changed.rowcount:
            return
        order = conn.execute(
            "SELECT * FROM recharge_orders WHERE id=?" + for_update(self._db.dialect),
            (oid,),
        ).fetchone()
        # A late payment on a closed order never entered the wallet.
        if order["status"] == "closed" and order["credited_at"] is None:
            _audit(conn, ts, str(actor_id), "credits.refund.failed", refund["refund_no"], {})
            return
        lock_account(conn, uid, ts, self._db.dialect)
        entries = conn.execute(
            """SELECT kind, grant_id, bucket, campaign_id, delta_micro_cny FROM credit_ledger
               WHERE refund_id=? AND recharge_order_id=? AND user_id=? ORDER BY id""",
            (rid, oid, uid),
        ).fetchall()
        amount = int(refund["amount_micro_cny"])
        if sum(-r["delta_micro_cny"] for r in entries if r["kind"] == "refund") != amount:
            raise MossworkError(
                ErrorCode.RECHARGE_STATE_INVALID, "refund ledger mismatch", status=409
            )
        for entry in entries:
            delta = -int(entry["delta_micro_cny"])
            if entry["kind"] == "debt_repay":
                conn.execute(
                    "UPDATE credit_accounts SET debt_micro_cny=debt_micro_cny-?,updated_at=? WHERE user_id=?",
                    (delta, ts, uid),
                )
            else:
                restored = conn.execute(
                    """UPDATE credit_grants SET remaining_micro_cny=remaining_micro_cny+?, expired_at=NULL
                       WHERE id=? AND recharge_order_id=? AND user_id=?
                         AND remaining_micro_cny+? <= initial_micro_cny""",
                    (delta, entry["grant_id"], oid, uid, delta),
                )
                if not restored.rowcount:
                    raise MossworkError(
                        ErrorCode.RECHARGE_STATE_INVALID, "refund grant mismatch", status=409
                    )
            _insert_ledger(
                conn,
                user_id=uid,
                grant_id=entry["grant_id"],
                campaign_id=entry["campaign_id"],
                usage_log_id=None,
                kind=entry["kind"],
                delta=delta,
                bucket=entry["bucket"],
                balance_after=net_balance(conn, uid),
                model_ref=None,
                pricing_id=None,
                meta={"reason": "original_refund_failed", "refund_id": rid},
                now=ts,
                recharge_order_id=oid,
                refund_id=rid,
            )
        # Restoring a bonus must not extend its original expiry.
        expire_due_grants(conn, uid, ts)
        conn.execute(
            "UPDATE recharge_orders SET refunded_micro_cny=refunded_micro_cny-? WHERE id=?",
            (amount, oid),
        )
        self._refresh_refund_status(conn, oid, ts)
        _audit(
            conn,
            ts,
            str(actor_id),
            "credits.refund.restored",
            refund["refund_no"],
            {"amount": amount},
        )

    def mark_refund_paid(
        self, refund_id: int, *, payout_ref: str, actor_id: int, now: int | None = None
    ) -> dict[str, Any]:
        ts = now if now is not None else now_ts()
        with self._db.transaction() as conn:
            updated = conn.execute(
                """
                UPDATE credit_refunds
                SET status = 'paid', payout_ref = ?, paid_at = ?
                WHERE id = ? AND status = 'approved' AND payout_method = 'offline'
                """,
                (payout_ref, ts, refund_id),
            )
            if updated.rowcount != 1:
                raise MossworkError(
                    ErrorCode.RECHARGE_STATE_INVALID,
                    "refund is not approved",
                    status=409,
                    details={"billing_issue": "refund_payout_invalid"},
                )
            _audit(
                conn,
                ts,
                str(actor_id),
                "credits.refund.paid",
                str(refund_id),
                {"payout_ref": payout_ref},
            )
        return {"id": refund_id, "status": "paid"}

    def reject_refund(
        self, refund_id: int, *, actor_id: int, now: int | None = None
    ) -> dict[str, Any]:
        ts = now if now is not None else now_ts()
        with self._db.transaction() as conn:
            refund = conn.execute(
                "SELECT * FROM credit_refunds WHERE id = ?" + for_update(self._db.dialect),
                (refund_id,),
            ).fetchone()
            if refund is None or str(refund["status"]) != "requested":
                raise MossworkError(
                    ErrorCode.RECHARGE_STATE_INVALID,
                    "refund cannot be rejected",
                    status=409,
                    details={"billing_issue": "refund_reviewed"},
                )
            conn.execute(
                "SELECT id FROM recharge_orders WHERE id=?" + for_update(self._db.dialect),
                (refund["order_id"],),
            ).fetchone()
            conn.execute(
                "UPDATE credit_refunds SET status = 'rejected', approved_by = ?, approved_at = ? WHERE id = ?",
                (actor_id, ts, refund_id),
            )
            self._refresh_refund_status(conn, refund["order_id"], ts)
        return {"id": refund_id, "status": "rejected"}

    def writeoff(
        self,
        user_id: int,
        *,
        amount_micro: int,
        reason: str,
        actor_id: int,
        now: int | None = None,
        review_transaction: Any | None = None,
    ) -> dict[str, int]:
        ts = now if now is not None else now_ts()
        if len(reason.strip()) < 5:
            raise MossworkError(ErrorCode.RECHARGE_STATE_INVALID, "reason is required", status=400)
        with (
            self._db.transaction()
            if review_transaction is None
            else nullcontext(review_transaction)
        ) as conn:
            account = lock_account(conn, user_id, ts, self._db.dialect)
            debt = int(account["debt_micro_cny"])
            if amount_micro <= 0 or amount_micro > debt:
                raise MossworkError(
                    ErrorCode.RECHARGE_STATE_INVALID,
                    "writeoff exceeds debt",
                    status=400,
                    details={"billing_issue": "writeoff_amount", "debt_cny": format_cny(debt)},
                )
            if (
                amount_micro >= writeoff_threshold_micro(conn)
                and review_transaction is None
                and not allow_same_actor(conn)
            ):
                raise MossworkError(
                    ErrorCode.APPROVAL_REQUIRED, "second approver required", status=202
                )
            conn.execute(
                "UPDATE credit_accounts SET debt_micro_cny = debt_micro_cny - ?, updated_at = ? WHERE user_id = ?",
                (amount_micro, ts, user_id),
            )
            _insert_ledger(
                conn,
                user_id=user_id,
                grant_id=None,
                campaign_id=None,
                usage_log_id=None,
                kind="writeoff",
                delta=amount_micro,
                balance_after=net_balance(conn, user_id),
                model_ref=None,
                pricing_id=None,
                meta={"reason": reason, "actor": actor_id},
                now=ts,
            )
            _audit(
                conn,
                ts,
                str(actor_id),
                "credits.debt.writeoff",
                str(user_id),
                {"amount": amount_micro},
            )
            available, _status, _reserved, remaining_debt = spendable_micro(conn, user_id)
        return {
            "written_off_micro_cny": amount_micro,
            "debt_micro_cny": remaining_debt,
            "available_micro_cny": available,
        }

    def list_orders(
        self,
        *,
        limit: int | None = 50,
        offset: int = 0,
        query: str = "",
        status: str = "",
        channel: str = "",
        user_id: int | None = None,
    ) -> list[dict[str, Any]]:
        filters = []
        params: list[Any] = []
        if user_id is not None:
            filters.append("o.user_id=?")
            params.append(user_id)
        if query.strip():
            q = query.strip()
            literal = q.replace("!", "!!").replace("%", "!%").replace("_", "!_")
            filters.append(
                "(LOWER(u.username) LIKE LOWER(?) ESCAPE '!' OR o.order_no=? OR o.payment_ref=?)"
            )
            params.extend([f"%{literal}%", q, q])
        if channel:
            filters.append("o.channel=?")
            params.append(channel)
        where = " AND ".join(filters) if filters else "1=1"
        status_filter = ""
        if status:
            status_filter = "WHERE CASE WHEN r.outstanding=1 THEN 'refunding' ELSE o.status END = ?"
            params.append(status)
        pagination = ""
        if limit is not None:
            pagination = "LIMIT ? OFFSET ?"
            params.extend((limit, offset))
        # A status filter depends on the payout priority. Otherwise rank refunds
        # only for the orders on this page, even for the global admin list.
        page_first = not status
        candidates = f"""SELECT o.id,{_REFUND_LIMIT_SQL} AS refund_limit,o.refunded_micro_cny
            FROM recharge_orders o LEFT JOIN users u ON u.id=o.user_id WHERE {where}
            {"ORDER BY o.created_at DESC,o.id DESC " + pagination if page_first else ""}"""
        with self._db.connect() as conn:
            # Wallet debits happen at approval. Filter before pagination and show
            # outstanding payouts ahead of completed ones. Ignore stale requests
            # left on orders whose principal was already refunded by another request.
            rows = conn.execute(
                f"""WITH candidates AS ({candidates}), refunds AS (
                    SELECT f.id, f.order_id, f.status, f.payout_method, f.refund_no,
                        CASE WHEN f.status='paid' OR (f.status='approved' AND f.payout_method='reversal')
                            OR (f.status='failed' AND EXISTS (
                                SELECT 1 FROM credit_ledger l WHERE l.refund_id=f.id
                                AND l.kind='refund' AND l.delta_micro_cny>0))
                            THEN 0 ELSE 1 END AS outstanding
                    FROM credit_refunds f JOIN candidates original ON original.id=f.order_id
                    WHERE f.status <> 'rejected'
                      AND (f.status <> 'requested' OR
                           f.amount_micro_cny <= original.refund_limit - original.refunded_micro_cny)
                ), ranked AS (
                    SELECT *, ROW_NUMBER() OVER (PARTITION BY order_id ORDER BY
                        outstanding DESC, CASE WHEN outstanding=1 AND status='failed' THEN 0 ELSE 1 END, id DESC
                    ) AS priority FROM refunds
                )
                SELECT o.*,u.username,r.status AS refund_status,r.payout_method,r.refund_no,r.outstanding,
                       t.channel_status AS review_reason, t.raw_json AS review_responses
                FROM candidates c JOIN recharge_orders o ON o.id=c.id
                LEFT JOIN users u ON u.id=o.user_id
                LEFT JOIN ranked r ON r.order_id=o.id AND r.priority=1
                LEFT JOIN payment_transactions t ON t.order_id=o.id AND t.provider=o.method
                    AND t.provider_txn_id=r.refund_no AND t.kind='refund' AND t.status='review'
                {status_filter}
                ORDER BY o.created_at DESC,o.id DESC {"" if page_first else pagination}""",
                tuple(params),
            ).fetchall()
        orders = []
        for row in rows:
            order = _order_dict(row)
            if user_id is None:
                order["username"] = row["username"]
            if row["outstanding"]:
                order["status"] = "refunding"
            if row["refund_status"]:
                order["refund"] = {
                    "status": row["refund_status"],
                    "payout_method": row["payout_method"],
                    "refund_no": row["refund_no"],
                }
                if user_id is None and row["review_reason"]:
                    order["refund"]["review_reason"] = row["review_reason"]
                    order["refund"]["review_responses"] = json.loads(row["review_responses"])
            order["refund_policy"] = self.refund_policy(row)
            orders.append(order)
        return orders

    def user_orders_page(self, user_id: int, page: int, page_size: int = 10) -> dict[str, Any]:
        with self._db.connect() as conn:
            total = conn.execute(
                "SELECT COUNT(*) FROM recharge_orders WHERE user_id=?", (user_id,)
            ).fetchone()[0]
        return {
            "items": self.list_orders(
                user_id=user_id, limit=page_size, offset=(page - 1) * page_size
            ),
            "total": int(total),
            "page": page,
            "page_size": page_size,
        }

    def list_refunds(self, *, limit: int = 50, offset: int = 0) -> list[dict[str, Any]]:
        with self._db.connect() as conn:
            rows = conn.execute(
                f"""
                SELECT r.*, u.username AS requester_name, owner.username, o.order_no,
                    t.channel_status AS review_reason, t.raw_json AS review_responses,
                    o.method AS payment_provider,
                    (r.status='requested' AND r.amount_micro_cny > {_REFUND_LIMIT_SQL}-o.refunded_micro_cny) AS exceeds_principal,
                    (SELECT payload FROM audit_log a WHERE a.action='credits.refund.red_invoice' AND a.target=r.refund_no LIMIT 1) AS red_record
                FROM credit_refunds r
                LEFT JOIN users u ON u.id = r.requested_by
                LEFT JOIN recharge_orders o ON o.id = r.order_id
                LEFT JOIN payment_transactions t ON t.order_id=o.id AND t.provider=o.method
                    AND t.provider_txn_id=r.refund_no AND t.kind='refund' AND t.status='review'
                LEFT JOIN users owner ON owner.id = o.user_id
                ORDER BY r.created_at DESC, r.id DESC
                LIMIT ? OFFSET ?
                """,
                (limit, offset),
            ).fetchall()
        return [
            {
                "id": int(row["id"]),
                "order_id": int(row["order_id"]),
                "order_no": row["order_no"],
                "exceeds_principal": bool(row["exceeds_principal"]),
                "review_reason": row["review_reason"],
                "review_responses": json.loads(row["review_responses"] or "{}"),
                "payment_provider": row["payment_provider"],
                "refund_no": str(row["refund_no"]),
                "username": row["username"],
                "requester_name": row["requester_name"],
                "status": str(row["status"]),
                "amount_micro_cny": int(row["amount_micro_cny"]),
                "amount_cny": format_cny(int(row["amount_micro_cny"])),
                "requested_by": int(row["requested_by"]),
                "approved_by": None if row["approved_by"] is None else int(row["approved_by"]),
                "payout_method": str(row["payout_method"]),
                "invoice_reversal": bool(row["invoice_reversal"]),
                "red_reference": json.loads(row["red_record"])["reference"]
                if row["red_record"]
                else None,
            }
            for row in rows
        ]

    def list_approvals(
        self, *, status: str = "pending", limit: int = 50, offset: int = 0
    ) -> list[dict[str, Any]]:
        with self._db.connect() as conn:
            rows = conn.execute(
                """
                SELECT a.*, u.username AS requester_name, owner.username, o.order_no
                FROM credit_approval_requests a
                LEFT JOIN users u ON u.id = a.requested_by
                LEFT JOIN recharge_orders o ON a.target_type = 'recharge_order' AND o.id = a.target_id
                LEFT JOIN users owner ON owner.id = CASE WHEN a.target_type = 'wallet'
                    THEN a.target_id ELSE o.user_id END
                WHERE a.status = ?
                ORDER BY a.created_at DESC, a.id DESC
                LIMIT ? OFFSET ?
                """,
                (status, limit, offset),
            ).fetchall()
        return [
            {
                "id": int(row["id"]),
                "kind": str(row["kind"]),
                "target_type": str(row["target_type"]),
                "username": row["username"],
                "requester_name": row["requester_name"],
                "order_no": row["order_no"],
                "target_id": int(row["target_id"]),
                "status": str(row["status"]),
                "requested_by": int(row["requested_by"]),
                "created_at": int(row["created_at"]),
            }
            for row in rows
        ]

    def record_invoice(
        self,
        *,
        user_id: int,
        username: str,
        title: str,
        amount_cny: str,
        order_no: str | None = None,
        reversal: bool = False,
    ) -> dict[str, str]:
        action = "credits.invoice.reversal" if reversal else "credits.invoice.request"
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO audit_log(ts, actor, action, target, payload) VALUES (?, ?, ?, ?, ?)",
                (
                    now_ts(),
                    username,
                    action,
                    str(user_id),
                    json.dumps(
                        {
                            "title": title,
                            "amount_cny": amount_cny,
                            "order_no": order_no,
                            "reversal": reversal,
                        },
                        ensure_ascii=False,
                    ),
                ),
            )
        return {"status": "reversal" if reversal else "requested"}

    def list_user_orders(self, user_id: int) -> list[dict[str, Any]]:
        return self.list_orders(user_id=user_id, limit=None)

    def credit_if_channel_paid(
        self,
        order_id: int,
        *,
        provider_txn_id: str,
        actor: str,
        now: int | None = None,
    ) -> dict[str, Any]:
        """Mark a pending order paid from a channel query, then post the grant."""
        ts = now if now is not None else now_ts()
        with self._db.transaction() as conn:
            current = conn.execute(
                "SELECT status FROM recharge_orders WHERE id = ?", (order_id,)
            ).fetchone()
            if current is None:
                raise MossworkError(ErrorCode.NOT_FOUND, "recharge order not found")
            if str(current["status"]) == "credited":
                return self.credit(order_id, actor=actor, now=ts, conn=conn)
            updated = conn.execute(
                """
                UPDATE recharge_orders
                SET status = 'paid', payment_ref = ?, paid_at = ?, updated_at = ?
                WHERE id = ? AND status = 'pending'
                """,
                (provider_txn_id, ts, ts, order_id),
            )
            if updated.rowcount == 1:
                conn.execute(
                    "UPDATE payment_transactions SET status='paid',channel_status='paid',provider_txn_id=?,updated_at=? WHERE order_id=? AND kind='payment'",
                    (provider_txn_id, ts, order_id),
                )
                return self.credit(order_id, actor=actor, now=ts, conn=conn)
            row = conn.execute("SELECT * FROM recharge_orders WHERE id = ?", (order_id,)).fetchone()
        return _order_dict(row)

    def approve_request(self, approval_id: int, *, actor_id: int) -> dict[str, Any]:
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM credit_approval_requests WHERE id = ?", (approval_id,)
            ).fetchone()
        if row is None:
            raise MossworkError(ErrorCode.NOT_FOUND, "approval not found")
        if int(row["requested_by"]) == actor_id:
            raise MossworkError(
                ErrorCode.FORBIDDEN,
                "reviewer must differ from requester",
                status=403,
                details={"billing_issue": "self_review"},
            )
        if str(row["status"]) != "pending":
            return {"id": approval_id, "status": str(row["status"])}
        if int(row["created_at"]) <= now_ts() - 72 * 3600:
            raise MossworkError(
                ErrorCode.RECHARGE_STATE_INVALID,
                "review expired",
                status=409,
                details={"billing_issue": "review_expired"},
            )
        if row["kind"] in {"wallet_adjust", "writeoff"}:
            from octop.infra.credits.operations import approve_wallet_review

            return approve_wallet_review(self._db, approval_id, actor_id)
        if row["kind"] == "batch_recharge":
            from octop.infra.credits.operations import approve_batch

            return approve_batch(self._db, approval_id, actor_id)
        if str(row["kind"]) != "recharge_confirm":
            raise MossworkError(
                ErrorCode.RECHARGE_STATE_INVALID, "approval kind is not executable", status=409
            )
        order = self._load_order(int(row["target_id"]))
        paid = self.confirm_paid(
            int(row["target_id"]),
            actor_id=actor_id,
            payment_ref=str(order["payment_ref"] or f"approval-{approval_id}"),
        )
        return {"id": approval_id, "status": "approved", "order": paid}

    def reject_request(
        self, approval_id: int, *, actor_id: int, reason: str, now: int | None = None
    ) -> dict[str, Any]:
        ts = now if now is not None else now_ts()
        if len(reason.strip()) < 5:
            raise MossworkError(ErrorCode.RECHARGE_STATE_INVALID, "reason is required", status=400)
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM credit_approval_requests WHERE id = ?", (approval_id,)
            ).fetchone()
            if row is None:
                raise MossworkError(ErrorCode.NOT_FOUND, "approval not found")
            if int(row["requested_by"]) == actor_id:
                raise MossworkError(
                    ErrorCode.FORBIDDEN,
                    "reviewer must differ from requester",
                    status=403,
                    details={"billing_issue": "self_review"},
                )
            if str(row["status"]) != "pending":
                return {"id": approval_id, "status": str(row["status"])}
            conn.execute(
                """
                UPDATE credit_approval_requests
                SET status = 'rejected', resolved_by = ?, resolved_at = ?, payload_json = ?
                WHERE id = ? AND status = 'pending'
                """,
                (
                    actor_id,
                    ts,
                    json.dumps({"reason": reason}, ensure_ascii=False),
                    approval_id,
                ),
            )
        return {"id": approval_id, "status": "rejected"}

    def resolve_order_id(self, reference: str) -> int:
        """Accept the public recharge number or the numeric id used by older clients."""
        value = reference.strip()
        if value.isascii() and value.isdecimal() and len(value) <= 19:
            order_id = int(value)
            if 0 < order_id < 2**63:
                return order_id
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT id FROM recharge_orders WHERE order_no=?", (value.upper(),)
            ).fetchone()
        if row is None:
            raise MossworkError(ErrorCode.NOT_FOUND, "recharge order not found")
        return int(row["id"])

    def _load_order(self, order_id: int) -> Any:
        with self._db.connect() as conn:
            row = conn.execute("SELECT * FROM recharge_orders WHERE id = ?", (order_id,)).fetchone()
        if row is None:
            raise MossworkError(ErrorCode.NOT_FOUND, "recharge order not found")
        return row

    def get_user_order(
        self, user_id: int, order_no_value: str, *, query: bool = False
    ) -> dict[str, Any]:
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM recharge_orders WHERE user_id = ? AND order_no = ?",
                (user_id, order_no_value),
            ).fetchone()
            if row is None:
                raise MossworkError(ErrorCode.NOT_FOUND, "recharge order not found")
            payload = _order_dict(row)
            if not query or row["channel"] != "online" or row["status"] != "pending":
                return payload
            remote = with_checkout(conn, row)
        if not remote["checkout_id"] and row["method"] not in (*MOCK_CHANNELS, *FUIOU_METHODS):
            return payload
        gateway = provider_for(row["method"], self._db, self._secret_repo, fuiou_config=self._fuiou)
        status = gateway.query(remote)
        if status.paid:
            if status.amount_micro_cny != row["principal_micro_cny"]:
                raise MossworkError(
                    ErrorCode.PAYMENT_AMOUNT_MISMATCH, "channel amount mismatch", status=409
                )
            return self.credit_if_channel_paid(
                int(row["id"]),
                provider_txn_id=status.provider_txn_id or f"query-{row['order_no']}",
                actor="query",
            )
        if status.closed and row["method"] in FUIOU_METHODS:
            ts = now_ts()
            with self._db.transaction() as conn:
                conn.execute(
                    "UPDATE recharge_orders SET status='closed',closed_at=?,updated_at=? WHERE id=? AND status='pending'",
                    (ts, ts, row["id"]),
                )
                current = conn.execute(
                    "SELECT * FROM recharge_orders WHERE id=?", (row["id"],)
                ).fetchone()
            return _order_dict(current)
        return {
            **payload,
            "provider_status": "unpaid",
            "queried": True,
            "code_url": remote["code_url"],
        }


def _package_bonus(conn: Any, amount_micro: int) -> tuple[int, int | None]:
    for package in recharge_packages(conn):
        if package["paid_micro_cny"] == amount_micro:
            return package["bonus_micro_cny"], package["bonus_valid_days"]
    return 0, None


def _needs_second_actor(conn: Any, order: Any) -> bool:
    principal = int(order["principal_micro_cny"])
    bonus = int(order["bonus_micro_cny"])
    if principal >= approval_threshold_micro(conn):
        return True
    return bool(principal and bonus * 1_000_000 > principal * bonus_ratio_cap_ppm(conn))


def debt_blocks(conn: Any, user_id: int) -> bool:
    row = conn.execute(
        "SELECT debt_micro_cny FROM credit_accounts WHERE user_id = ?",
        (user_id,),
    ).fetchone()
    return row is not None and int(row["debt_micro_cny"]) > 0


def _clawback_bonus(
    conn: Any, order: Any, refund_amount: int, now: int, dialect: str, refund_id: int
) -> int:
    bonus = int(order["bonus_micro_cny"])
    remaining_cash = _refund_limit(order) - int(order["refunded_micro_cny"])
    if bonus <= 0 or remaining_cash <= 0:
        return 0
    grant = conn.execute(
        """
        SELECT id, remaining_micro_cny
        FROM credit_grants
        WHERE recharge_order_id = ? AND bucket = 'bonus' AND expired_at IS NULL AND expires_at > ?
        """,
        (int(order["id"]), now),
    ).fetchone()
    if grant is None:
        return 0
    used_deduction = 0
    if deduct_used_bonus(conn):
        # A previous refund is not consumption of the bonus.
        used = conn.execute(
            """SELECT COALESCE(SUM(-delta_micro_cny), 0) FROM credit_ledger
               WHERE grant_id=? AND kind='consume'""",
            (grant["id"],),
        ).fetchone()[0]
        used_deduction = min(refund_amount, int(used) * refund_amount // _refund_limit(order))
    ratio_remaining = int(grant["remaining_micro_cny"]) * refund_amount // remaining_cash
    if ratio_remaining <= 0:
        return used_deduction
    fefo_debit(
        conn,
        user_id=int(order["user_id"]),
        amount=ratio_remaining,
        kind="adjust",
        now=now,
        bucket="bonus",
        refund_id=refund_id,
        recharge_order_id=int(order["id"]),
        dialect=dialect,
        meta={"reason": "refund_bonus_clawback", "order_id": int(order["id"])},
    )
    return ratio_remaining + used_deduction


def auto_credit_enabled(db: DatabasePool) -> bool:
    with db.connect() as conn:
        return auto_credit_on_paid(conn)
