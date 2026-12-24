"""FEFO credit grants, usage pricing, and ledger writes.

Amounts are integer micro-CNY (1 CNY = 1_000_000 micro-CNY). Token prices are
micro-CNY per 1,000,000 tokens and round up to 1 micro-CNY. Refs that start
with ``plugin:`` store a per-call price in ``input_micro_cny_per_1m`` and are
not divided by 1_000_000.
"""

from __future__ import annotations

import json
import logging
import os
from contextlib import nullcontext
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal

from octop.infra.credits.policy import PAID_EXPIRES_AT, deduction_policy
from octop.infra.db.pool import DatabasePool
from octop.infra.db.repos._base import now_ts
from octop.infra.db.repos.credit_usage import POLICY_CREDIT_BILLING as POLICY_CREDIT_BILLING
from octop.infra.db.repos.credit_usage import ModelPricingRow as ModelPricingRow
from octop.infra.db.repos.credit_usage import _cell, capture_usage_price
from octop.infra.db.repos.credit_usage import credit_billing_enabled as credit_billing_enabled
from octop.infra.db.repos.credit_usage import lookup_exact_pricing as lookup_exact_pricing
from octop.infra.db.repos.credit_usage import lookup_pricing as lookup_pricing
from octop.infra.errors import ErrorCode, MossworkError

logger = logging.getLogger(__name__)

MIN_BALANCE_MICRO = 50_000
PLUGIN_PREFIX = "plugin:"

LedgerKind = Literal[
    "redeem",
    "consume",
    "expire",
    "adjust",
    "topup",
    "bonus",
    "refund",
    "debt",
    "debt_repay",
    "writeoff",
]
GrantSource = Literal[
    "voucher",
    "manual_adjust",
    "topup",
    "topup_bonus",
    "prepaid_card",
    "card_bonus",
    "compensation",
    "credit_line",
]
SOURCE_BUCKET = {
    "voucher": "promo",
    "manual_adjust": "comp",
    "compensation": "comp",
    "topup": "paid",
    "prepaid_card": "paid",
    "topup_bonus": "bonus",
    "card_bonus": "bonus",
    "credit_line": "credit",
}


def for_update(dialect: str) -> str:
    return " FOR UPDATE" if dialect == "postgresql" else ""


def min_balance_micro() -> int:
    raw = os.environ.get("MOSSWORK_CREDIT_MIN_BALANCE_MICRO", str(MIN_BALANCE_MICRO))
    try:
        value = int(raw)
    except ValueError:
        return MIN_BALANCE_MICRO
    return value if value > 0 else MIN_BALANCE_MICRO


def adjust_allows_partial() -> bool:
    return os.environ.get("MOSSWORK_CREDIT_ADJUST_ALLOW_PARTIAL", "").strip() in {
        "1",
        "true",
        "yes",
    }


def cny_to_micro(value: Decimal | str | int | float) -> int:
    rounded = Decimal(str(value)).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
    return int(rounded.scaleb(6))


def format_cny(micro: int) -> str:
    if micro % 10_000:
        return format_precise_cny(micro)
    sign = "-" if micro < 0 else ""
    whole = abs(int(micro))
    return f"{sign}{whole // 1_000_000}.{whole % 1_000_000 // 10_000:02d}"


def format_precise_cny(micro: int) -> str:
    return f"{Decimal(micro).scaleb(-6):.6f}"


def calculate_usage_micro_cny(
    *,
    uncached_input_tokens: int,
    cache_read_tokens: int,
    cache_write_tokens: int,
    output_tokens: int,
    pricing: ModelPricingRow,
) -> int:
    if pricing.model_ref.startswith(PLUGIN_PREFIX) or pricing.unit in {"call", "image", "second"}:
        price = plugin_unit_micro(pricing)
        return price if price > 0 else 0
    numerator = (
        max(0, uncached_input_tokens) * pricing.input_micro_cny_per_1m
        + max(0, cache_read_tokens) * pricing.cache_read_micro_cny_per_1m
        + max(0, cache_write_tokens) * pricing.cache_write_micro_cny_per_1m
        + max(0, output_tokens) * pricing.output_micro_cny_per_1m
    )
    if numerator == 0:
        return 0
    return (numerator + 999_999) // 1_000_000


def plugin_unit_micro(pricing: ModelPricingRow) -> int:
    if pricing.unit_price_micro_cny is not None:
        return int(pricing.unit_price_micro_cny)
    return pricing.input_micro_cny_per_1m


def lock_wallet(conn: Any, user_id: int) -> None:
    # Compatible with the KEY SHARE locks PostgreSQL acquires for FK inserts.
    # SQLitePool.transaction already holds the database write lock.
    if getattr(conn, "dialect", "sqlite") == "postgresql":
        conn.execute("SELECT id FROM users WHERE id=? FOR NO KEY UPDATE", (user_id,)).fetchone()


RESERVED_MICRO_CNY_SQL = """
    COALESCE((SELECT SUM(a.amount_micro_cny)
              FROM credit_plugin_allocations a
              JOIN credit_plugin_operations op ON op.user_id=a.user_id AND op.operation_key=a.operation_key
              WHERE a.grant_id=g.id AND op.status='reserved'), 0)
"""


def _grant_order(conn: Any) -> str:
    policy = deduction_policy(conn)
    order = "expires_at ASC, priority ASC, id ASC"
    if policy == "fefo_all":
        return order
    if policy == "paid_first":
        return "CASE WHEN bucket = 'paid' THEN 0 ELSE 1 END ASC, " + order
    return "CASE WHEN bucket = 'paid' THEN 1 ELSE 0 END ASC, " + order


def available_grants(
    conn: Any, user_id: int, now: int, *, campaign_id: int | None = None
) -> list[Any]:
    scope = "" if campaign_id is None else " AND g.campaign_id=?"
    params = (user_id, now) if campaign_id is None else (user_id, now, campaign_id)
    return list(
        conn.execute(
            f"""SELECT g.id, g.campaign_id, g.expires_at, g.source, g.remaining_micro_cny - {RESERVED_MICRO_CNY_SQL} AS available_micro_cny
            FROM credit_grants g WHERE g.user_id=? AND g.expires_at>? AND g.expired_at IS NULL
            AND g.remaining_micro_cny>0 {scope} ORDER BY {_grant_order(conn)}""",
            params,
        ).fetchall()
    )


def spendable_remaining(conn: Any, user_id: int, now: int) -> int:
    return int(
        conn.execute(
            f"""SELECT COALESCE(SUM(g.remaining_micro_cny - {RESERVED_MICRO_CNY_SQL}),0)
           FROM credit_grants g WHERE g.user_id=? AND g.expires_at>? AND g.expired_at IS NULL
           AND g.remaining_micro_cny>0""",
            (user_id, now),
        ).fetchone()[0]
    )


def reserved_plugin_micro(conn: Any, user_id: int) -> int:
    return int(
        conn.execute(
            "SELECT COALESCE(SUM(amount_micro_cny),0) FROM credit_plugin_operations "
            "WHERE user_id=? AND status='reserved'",
            (user_id,),
        ).fetchone()[0]
    )


def _active_remaining(conn: Any, user_id: int) -> int:
    row = conn.execute(
        """
        SELECT COALESCE(SUM(remaining_micro_cny), 0) AS total
        FROM credit_grants
        WHERE user_id = ? AND expired_at IS NULL AND remaining_micro_cny > 0
        """,
        (user_id,),
    ).fetchone()
    return int(row["total"])


def lock_account(conn: Any, user_id: int, now: int, dialect: str) -> Any:
    lock_wallet(conn, user_id)
    conn.execute(
        """
        INSERT INTO credit_accounts(user_id, created_at, updated_at)
        VALUES (?, ?, ?)
        ON CONFLICT(user_id) DO NOTHING
        """,
        (user_id, now, now),
    )
    return conn.execute(
        f"SELECT * FROM credit_accounts WHERE user_id = ?{for_update(dialect)}",
        (user_id,),
    ).fetchone()


def account_debt(conn: Any, user_id: int) -> int:
    row = conn.execute(
        "SELECT debt_micro_cny FROM credit_accounts WHERE user_id = ?",
        (user_id,),
    ).fetchone()
    return 0 if row is None else int(row["debt_micro_cny"])


def net_balance(conn: Any, user_id: int) -> int:
    return _active_remaining(conn, user_id) - account_debt(conn, user_id)


def _bucket_totals(conn: Any, user_id: int) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT bucket, COALESCE(SUM(remaining_micro_cny), 0) AS total, MIN(expires_at) AS expires_at
        FROM credit_grants
        WHERE user_id = ? AND expired_at IS NULL AND remaining_micro_cny > 0
        GROUP BY bucket
        ORDER BY bucket
        """,
        (user_id,),
    ).fetchall()
    totals = []
    for row in rows:
        expires_at = int(row["expires_at"]) if row["expires_at"] is not None else None
        totals.append(
            {
                "bucket": str(row["bucket"]),
                "remaining_micro_cny": int(row["total"]),
                "remaining_cny": format_cny(int(row["total"])),
                "expires_at": expires_at,
                "expires_label": "长期有效"
                if expires_at is not None and expires_at >= PAID_EXPIRES_AT
                else None,
            }
        )
    return totals


def spendable_micro(conn: Any, user_id: int, now: int | None = None) -> tuple[int, str, int, int]:
    """Return spendable balance, status, reserved, and debt."""
    account = conn.execute(
        "SELECT status, reserved_micro_cny, debt_micro_cny FROM credit_accounts WHERE user_id = ?",
        (user_id,),
    ).fetchone()
    remaining = spendable_remaining(conn, user_id, now if now is not None else now_ts())
    if account is None:
        return remaining, "active", 0, 0
    reserved = int(account["reserved_micro_cny"])
    debt = int(account["debt_micro_cny"])
    status = str(account["status"])
    if status != "active":
        return 0, status, reserved, debt
    return max(0, remaining - reserved - debt), status, reserved, debt


def expire_all_due(db: DatabasePool, now: int | None = None) -> int:
    """Zero every grant past its expiry and expire claimed vouchers past the campaign."""
    ts = now if now is not None else now_ts()
    with db.connect() as conn:
        rows = conn.execute(
            """
            SELECT user_id FROM credit_grants
            WHERE expired_at IS NULL AND expires_at <= ? AND remaining_micro_cny > 0
            UNION SELECT user_id FROM credit_plugin_operations WHERE status='reserved' AND expires_at<=?
            """,
            (ts, ts),
        ).fetchall()
    for row in rows:
        with db.transaction() as conn:
            expire_due_grants(conn, int(row["user_id"]), ts)
    vouchers = expire_lapsed_claimed_vouchers(db, ts)
    if vouchers:
        logger.info("expired %s claimed vouchers past campaign validity", vouchers)
    return len(rows)


def expire_lapsed_claimed_vouchers(db: DatabasePool, now: int) -> int:
    """Expire unused and claimed vouchers once an activity reaches its end."""
    with db.transaction() as conn:
        changed = conn.execute(
            """UPDATE promo_vouchers SET status='expired'
               WHERE status IN ('unclaimed','claimed') AND campaign_id IN (
                 SELECT id FROM promo_campaigns WHERE ends_at <= ? OR status='ended'
               )""",
            (now,),
        )
        return int(changed.rowcount)


def expire_due_grants(conn: Any, user_id: int, now: int) -> None:
    lock_wallet(conn, user_id)
    conn.execute(
        """UPDATE credit_plugin_operations SET status='abandoned'
           WHERE user_id=? AND status='reserved' AND expires_at<=?""",
        (user_id, now),
    )
    rows = conn.execute(
        f"""SELECT g.id, g.campaign_id, g.bucket, g.remaining_micro_cny, {RESERVED_MICRO_CNY_SQL} AS held
            FROM credit_grants g WHERE g.user_id=? AND g.expired_at IS NULL AND g.expires_at<=?
            ORDER BY g.expires_at,g.id""",
        (user_id, now),
    ).fetchall()
    for row in rows:
        held = int(row["held"])
        expired = int(row["remaining_micro_cny"]) - held
        if held and not expired:
            continue
        conn.execute(
            "UPDATE credit_grants SET remaining_micro_cny=?, expired_at=? WHERE id=?",
            (held, None if held else now, row["id"]),
        )
        if expired:
            _insert_ledger(
                conn,
                user_id=user_id,
                grant_id=int(row["id"]),
                campaign_id=row["campaign_id"],
                usage_log_id=None,
                kind="expire",
                bucket=row["bucket"],
                delta=-expired,
                balance_after=_active_remaining(conn, user_id),
                model_ref=None,
                pricing_id=None,
                meta={},
                now=now,
            )


def assert_credit_precheck(
    db: DatabasePool, user_id: int, *, model_ref: str | None, now: int | None = None
) -> None:
    """Balance floor and priced-model gate for accounts with credit billing on."""
    ts = now if now is not None else now_ts()
    error = None
    with db.transaction() as conn:
        if not credit_billing_enabled(conn, user_id):
            return
        expire_due_grants(conn, user_id, ts)
        available, status, _reserved, _debt = spendable_micro(conn, user_id, ts)
        if status == "frozen":
            error = MossworkError(
                ErrorCode.CREDIT_ACCOUNT_FROZEN,
                "credit account frozen",
                details={"available_micro_cny": 0},
            )
        elif available + _reserved < min_balance_micro():
            error = MossworkError(
                ErrorCode.CREDIT_EXHAUSTED,
                "token credit exhausted",
                details={
                    "available_micro_cny": available,
                    "minimum_micro_cny": min_balance_micro(),
                },
            )
        elif model_ref:
            pricing = lookup_pricing(conn, model_ref, ts)
            if pricing is None:
                error = MossworkError(
                    ErrorCode.MODEL_PRICING_MISSING,
                    "model pricing missing",
                    details={"model": model_ref},
                )
    if error:
        raise error


def _insert_ledger(
    conn: Any,
    *,
    user_id: int,
    grant_id: int | None,
    campaign_id: int | None,
    usage_log_id: int | None,
    kind: str,
    delta: int,
    balance_after: int,
    model_ref: str | None,
    pricing_id: int | None,
    meta: dict[str, Any],
    now: int,
    bucket: str | None = None,
    cost_micro_cny: int | None = None,
    hold_id: int | None = None,
    recharge_order_id: int | None = None,
    refund_id: int | None = None,
) -> None:
    conn.execute(
        """
        INSERT INTO credit_ledger(
          user_id, grant_id, campaign_id, usage_log_id, kind,
          delta_micro_cny, balance_after_micro_cny, model_ref, pricing_id,
          meta_json, created_at, bucket, cost_micro_cny, hold_id,
          recharge_order_id, refund_id
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            user_id,
            grant_id,
            campaign_id,
            usage_log_id,
            kind,
            delta,
            balance_after,
            model_ref,
            pricing_id,
            json.dumps(meta, ensure_ascii=False, sort_keys=True),
            now,
            bucket,
            cost_micro_cny,
            hold_id,
            recharge_order_id,
            refund_id,
        ),
    )
    if pricing_id is not None:
        conn.execute(
            "UPDATE model_pricing SET locked_at = COALESCE(locked_at, ?) WHERE id = ?",
            (now, pricing_id),
        )


def fefo_debit(
    conn: Any,
    *,
    user_id: int,
    amount: int,
    kind: Literal["consume", "adjust", "refund"],
    now: int,
    usage_log_id: int | None = None,
    model_ref: str | None = None,
    pricing_id: int | None = None,
    meta: dict[str, Any] | None = None,
    allow_partial: bool = False,
    dialect: str = "sqlite",
    campaign_id: int | None = None,
    hold_id: int | None = None,
    bucket: str | None = None,
    cost_micro_cny: int | None = None,
    recharge_order_id: int | None = None,
    refund_id: int | None = None,
) -> int:
    """Debit ``amount`` micro-CNY. Non-paid buckets go first, then FEFO. Returns the amount taken."""
    # A zero-price model call still incurs upstream cost and consumes budget.
    free_usage = amount == 0 and kind == "consume" and pricing_id is not None
    if amount <= 0 and not free_usage:
        return 0
    if usage_log_id is not None and hold_id is None:
        existing = conn.execute(
            "SELECT 1 FROM credit_ledger WHERE usage_log_id = ? LIMIT 1",
            (usage_log_id,),
        ).fetchone()
        if existing is not None:
            return 0
    lock_wallet(conn, user_id)
    order = _grant_order(conn)
    bucket_sql = ""
    params: list[Any] = [user_id, now]
    if bucket is not None:
        bucket_sql = " AND bucket = ?"
        params.append(bucket)
    if campaign_id is not None:
        bucket_sql += " AND campaign_id = ?"
        params.append(campaign_id)
    if recharge_order_id is not None:
        bucket_sql += " AND recharge_order_id = ?"
        params.append(recharge_order_id)
    rows = conn.execute(
        f"""
        SELECT g.id, g.campaign_id, g.remaining_micro_cny - {RESERVED_MICRO_CNY_SQL} AS available, g.bucket
        FROM credit_grants g
        WHERE user_id = ? AND expired_at IS NULL AND remaining_micro_cny > 0 AND expires_at > ?
        {bucket_sql}
        ORDER BY {order}{for_update(dialect)}
        """,
        params,
    ).fetchall()
    need = amount
    taken = 0
    parts: list[tuple[Any, int]] = []
    for row in rows:
        if need <= 0:
            break
        have = int(row["available"])
        if have <= 0:
            continue
        piece = min(have, need)
        parts.append((row, piece))
        need -= piece
        taken += piece
    if need > 0 and kind == "adjust" and not allow_partial:
        raise MossworkError(
            ErrorCode.CREDIT_ADJUST_INSUFFICIENT,
            "insufficient credit to debit",
            status=409,
            details={"requested_micro_cny": amount, "available_micro_cny": taken},
        )
    overflow = need if kind == "consume" and need > 0 else 0
    base_meta = dict(meta or {})
    for index, (row, piece) in enumerate(parts):
        conn.execute(
            "UPDATE credit_grants SET remaining_micro_cny = remaining_micro_cny - ? WHERE id = ?",
            (piece, int(row["id"])),
        )
        entry_meta = dict(base_meta)
        if overflow and index == len(parts) - 1:
            entry_meta["overflow_micro_cny"] = overflow
        _insert_ledger(
            conn,
            user_id=user_id,
            grant_id=int(row["id"]),
            campaign_id=row["campaign_id"],
            usage_log_id=usage_log_id,
            kind=kind,
            delta=-piece,
            balance_after=net_balance(conn, user_id),
            model_ref=model_ref,
            pricing_id=pricing_id,
            meta=entry_meta,
            now=now,
            bucket=str(row["bucket"]) if row["bucket"] is not None else None,
            cost_micro_cny=cost_micro_cny if index == len(parts) - 1 else None,
            hold_id=hold_id,
            recharge_order_id=recharge_order_id,
            refund_id=refund_id,
        )
    if not parts and (overflow or kind == "adjust" or free_usage):
        _insert_ledger(
            conn,
            user_id=user_id,
            grant_id=None,
            campaign_id=campaign_id,
            usage_log_id=usage_log_id,
            kind=kind,
            delta=0,
            balance_after=net_balance(conn, user_id),
            model_ref=model_ref,
            pricing_id=pricing_id,
            meta={
                **base_meta,
                **(
                    {"requested_micro_cny": -amount, "applied_micro_cny": 0}
                    if kind == "adjust"
                    else {"overflow_micro_cny": overflow}
                    if overflow
                    else {}
                ),
            },
            now=now,
            cost_micro_cny=cost_micro_cny,
            hold_id=hold_id,
        )
    if overflow and kind == "consume":
        _record_debt(
            conn,
            user_id=user_id,
            amount=overflow,
            now=now,
            hold_id=hold_id,
            model_ref=model_ref,
            pricing_id=pricing_id,
            meta=base_meta,
            dialect=dialect,
        )
    return taken


def _record_debt(
    conn: Any,
    *,
    user_id: int,
    amount: int,
    now: int,
    hold_id: int | None,
    model_ref: str | None,
    pricing_id: int | None,
    meta: dict[str, Any],
    dialect: str,
) -> None:
    if amount <= 0:
        return
    account = lock_account(conn, user_id, now, dialect)
    conn.execute(
        """
        UPDATE credit_accounts
        SET debt_micro_cny = debt_micro_cny + ?, updated_at = ?, version = version + 1
        WHERE user_id = ?
        """,
        (amount, now, user_id),
    )
    if int(account["auto_freeze_on_debt"]) == 1 and str(account["status"]) == "active":
        conn.execute(
            """
            UPDATE credit_accounts
            SET status = 'frozen', frozen_reason = ?, frozen_at = ?, updated_at = ?
            WHERE user_id = ? AND status = 'active'
            """,
            ("debt", now, now, user_id),
        )
    _insert_ledger(
        conn,
        user_id=user_id,
        grant_id=None,
        campaign_id=None,
        usage_log_id=None,
        kind="debt",
        delta=-amount,
        balance_after=net_balance(conn, user_id),
        model_ref=model_ref,
        pricing_id=pricing_id,
        meta=meta,
        now=now,
        hold_id=hold_id,
    )


def grant_credit(
    conn: Any,
    *,
    user_id: int,
    amount: int,
    expires_at: int,
    source: GrantSource,
    kind: str,
    now: int,
    campaign_id: int | None = None,
    voucher_id: int | None = None,
    meta: dict[str, Any] | None = None,
    bucket: str | None = None,
    refundable: int = 0,
    priority: int = 0,
    recharge_order_id: int | None = None,
    cost_basis_ppm: int = 1_000_000,
    dialect: str = "sqlite",
) -> int:
    if amount <= 0:
        raise MossworkError(ErrorCode.FORBIDDEN, "credit amount must be positive", status=400)
    chosen = bucket or SOURCE_BUCKET[source]
    if chosen == "paid":
        expires_at = PAID_EXPIRES_AT
        refundable = 1
    grant_id = conn.execute(
        """
        INSERT INTO credit_grants(
          user_id, campaign_id, voucher_id, source, initial_micro_cny,
          remaining_micro_cny, expires_at, expired_at, created_at,
          bucket, refundable, priority, recharge_order_id, cost_basis_ppm
        ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, ?, ?)
        RETURNING id
        """,
        (
            user_id,
            campaign_id,
            voucher_id,
            source,
            amount,
            amount,
            expires_at,
            now,
            chosen,
            refundable,
            priority,
            recharge_order_id,
            cost_basis_ppm,
        ),
    ).fetchone()
    if grant_id is None:
        raise MossworkError(ErrorCode.INTERNAL_ERROR, "credit grant insert failed")
    new_id = int(grant_id["id"])
    _insert_ledger(
        conn,
        user_id=user_id,
        grant_id=new_id,
        campaign_id=campaign_id,
        usage_log_id=None,
        kind=kind,
        delta=amount,
        balance_after=net_balance(conn, user_id),
        model_ref=None,
        pricing_id=None,
        meta=meta or {},
        now=now,
        bucket=chosen,
        recharge_order_id=recharge_order_id,
    )
    _repay_debt_from_grant(
        conn,
        user_id=user_id,
        grant_id=new_id,
        now=now,
        dialect=dialect,
        meta=meta or {},
    )
    return new_id


def _repay_debt_from_grant(
    conn: Any,
    *,
    user_id: int,
    grant_id: int,
    now: int,
    dialect: str,
    meta: dict[str, Any],
) -> int:
    account = lock_account(conn, user_id, now, dialect)
    debt = int(account["debt_micro_cny"])
    if debt <= 0:
        return 0
    grant = conn.execute(
        "SELECT remaining_micro_cny, bucket, campaign_id FROM credit_grants WHERE id = ?",
        (grant_id,),
    ).fetchone()
    if grant is None:
        return 0
    repay = min(debt, int(grant["remaining_micro_cny"]))
    if repay <= 0:
        return 0
    before = debt
    conn.execute(
        "UPDATE credit_grants SET remaining_micro_cny = remaining_micro_cny - ? WHERE id = ?",
        (repay, grant_id),
    )
    conn.execute(
        """
        UPDATE credit_accounts
        SET debt_micro_cny = debt_micro_cny - ?, updated_at = ?, version = version + 1
        WHERE user_id = ?
        """,
        (repay, now, user_id),
    )
    if debt == repay and str(account["status"]) == "frozen" and account["frozen_reason"] == "debt":
        conn.execute(
            """
            UPDATE credit_accounts
            SET status = 'active', frozen_reason = NULL, frozen_at = NULL, updated_at = ?
            WHERE user_id = ?
            """,
            (now, user_id),
        )
    entry = {**meta, "debt_before": before, "debt_after": before - repay}
    _insert_ledger(
        conn,
        user_id=user_id,
        grant_id=grant_id,
        campaign_id=grant["campaign_id"],
        usage_log_id=None,
        kind="debt_repay",
        delta=-repay,
        balance_after=net_balance(conn, user_id),
        model_ref=None,
        pricing_id=None,
        meta=entry,
        now=now,
        bucket=str(grant["bucket"]),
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
        meta=entry,
        now=now,
    )
    return repay


def _cost_micro(
    *,
    uncached_input_tokens: int,
    cache_read_tokens: int,
    cache_write_tokens: int,
    output_tokens: int,
    pricing: ModelPricingRow,
) -> int | None:
    rates = (
        (uncached_input_tokens, pricing.cost_input_micro_cny_per_1m),
        (cache_read_tokens, pricing.cost_cache_read_micro_cny_per_1m),
        (cache_write_tokens, pricing.cost_cache_write_micro_cny_per_1m),
        (output_tokens, pricing.cost_output_micro_cny_per_1m),
    )
    if any(tokens > 0 and rate is None for tokens, rate in rates):
        return None
    return (sum(max(tokens, 0) * (rate or 0) for tokens, rate in rates) + 999_999) // 1_000_000


def usage_snapshot(pricing: ModelPricingRow, usage: dict[str, Any]) -> dict[str, Any]:
    return {
        "usage": {
            k: int(usage.get(k) or 0)
            for k in (
                "uncached_input_tokens",
                "cache_read_tokens",
                "cache_write_tokens",
                "output_tokens",
                "units",
            )
        },
        "rates": json.loads(pricing.snapshot()),
    }


def settle_measured_usage(
    db: DatabasePool,
    *,
    usage_log_id: int,
    user_id: int,
    model_ref: str,
    uncached_input_tokens: int,
    cache_read_tokens: int,
    cache_write_tokens: int,
    output_tokens: int,
    now: int | None = None,
) -> int:
    """Price one usage row and debit FEFO grants. Returns micro-CNY charged."""
    ts = now if now is not None else now_ts()
    with db.transaction() as conn:
        if not credit_billing_enabled(conn, user_id):
            return 0
        if conn.execute(
            "SELECT 1 FROM credit_ledger WHERE usage_log_id = ? AND kind = 'consume' LIMIT 1",
            (usage_log_id,),
        ).fetchone():
            return 0
        lock_account(conn, user_id, ts, db.dialect)
        expire_due_grants(conn, user_id, ts)
        pricing = lookup_pricing(conn, model_ref, ts)
        if pricing is None:
            raise MossworkError(
                ErrorCode.MODEL_PRICING_MISSING,
                "model pricing missing",
                details={"model": model_ref},
            )
        cost = calculate_usage_micro_cny(
            uncached_input_tokens=uncached_input_tokens,
            cache_read_tokens=cache_read_tokens,
            cache_write_tokens=cache_write_tokens,
            output_tokens=output_tokens,
            pricing=pricing,
        )
        basis = _cost_micro(
            uncached_input_tokens=uncached_input_tokens,
            cache_read_tokens=cache_read_tokens,
            cache_write_tokens=cache_write_tokens,
            output_tokens=output_tokens,
            pricing=pricing,
        )
        charged = fefo_debit(
            conn,
            user_id=user_id,
            amount=cost,
            kind="consume",
            now=ts,
            usage_log_id=usage_log_id,
            model_ref=pricing.model_ref,
            pricing_id=pricing.id,
            allow_partial=True,
            dialect=db.dialect,
            cost_micro_cny=basis,
        )
        conn.execute(
            """
            UPDATE usage_log
            SET billing_status = 'settled', sell_micro_cny = ?, cost_micro_cny = ?, pricing_id = ?
            WHERE id = ?
            """,
            (charged, basis, pricing.id, usage_log_id),
        )
        return charged


def settle_usage(
    db: DatabasePool,
    *,
    usage_log_id: int,
    user_id: int | None = None,
    model_ref: str | None = None,
    uncached_input_tokens: int | None = None,
    cache_read_tokens: int | None = None,
    cache_write_tokens: int | None = None,
    output_tokens: int | None = None,
    now: int | None = None,
) -> int:
    """Settle the immutable usage and price snapshot once. Return the actual debit."""
    try:
        return _settle_usage_by_id(db, usage_log_id, user_id, now)
    except Exception as error:
        # The debit transaction has rolled back. Keep a compact diagnostic
        # independently so workers can continue with the other pending rows.
        try:
            label = error.code.value if isinstance(error, MossworkError) else type(error).__name__
            with db.transaction() as conn:
                conn.execute(
                    """UPDATE credit_usage_settlements SET attempts=attempts+1,last_error=?,last_attempt_at=?
                       WHERE usage_log_id=? AND status<>'settled'""",
                    (label, now_ts(), usage_log_id),
                )
                item = conn.execute(
                    """SELECT u.* FROM usage_log u JOIN credit_usage_settlements s ON s.usage_log_id=u.id
                    WHERE u.id=? AND s.status IN ('missing_price','pending')""",
                    (usage_log_id,),
                ).fetchone()
            if item is not None and (user_id is None or user_id == int(item["user_id"])):
                from octop.infra.credits.holds import record_legacy_failure

                record_legacy_failure(
                    db,
                    usage_log_id=usage_log_id,
                    user_id=int(item["user_id"]),
                    model_ref=str(item["model"]),
                    error=label,
                    now=now,
                    usage={
                        key: int(item[key])
                        for key in (
                            "uncached_input_tokens",
                            "cache_read_tokens",
                            "cache_write_tokens",
                            "output_tokens",
                        )
                    },
                )
        except Exception:
            logger.exception(
                "failed to record settlement attempt for usage_log_id=%s", usage_log_id
            )
        raise


def _settle_usage_by_id(
    db: DatabasePool, usage_log_id: int, user_id: int | None, now: int | None
) -> int:
    ts = now if now is not None else now_ts()
    with db.connect() as conn:
        entry = conn.execute(
            """SELECT s.status,u.user_id,u.ts,u.model,u.billing_status,u.uncached_input_tokens,u.cache_read_tokens,u.cache_write_tokens,u.output_tokens FROM usage_log u
               LEFT JOIN credit_usage_settlements s ON u.id=s.usage_log_id WHERE u.id=?""",
            (usage_log_id,),
        ).fetchone()
    if entry is None:
        raise MossworkError(ErrorCode.NOT_FOUND, "usage record not found")
    owner = int(entry["user_id"])
    if user_id is not None and owner != user_id:
        raise MossworkError(ErrorCode.FORBIDDEN, "usage owner mismatch")
    if entry["status"] is None:
        # Provider-managed usage belongs to the enterprise token quota.
        return 0
    if entry["status"] == "settled":
        return 0
    if entry["status"] in ("missing_price", "legacy_review"):
        # Persist a repaired snapshot before the debit transaction so failures
        # cannot cause subsequent attempts to use edited rates.
        with db.transaction() as conn:
            lock_wallet(conn, owner)
            status = conn.execute(
                "SELECT status FROM credit_usage_settlements WHERE usage_log_id=?", (usage_log_id,)
            ).fetchone()["status"]
            if status in ("missing_price", "legacy_review"):
                price = lookup_pricing(conn, entry["model"], int(entry["ts"]))
                if status == "legacy_review":
                    verified = (
                        None
                        if price is None
                        else conn.execute(
                            """SELECT 1 FROM model_pricing m JOIN user_policies p ON p.user_id=?
                           WHERE m.id=? AND m.updated_at<=? AND p.name='credit_billing' AND
                           p.enabled=1 AND p.value='1' AND p.updated_at<=?""",
                            (owner, price.id, entry["ts"], entry["ts"]),
                        ).fetchone()
                    )
                    if verified is None:
                        raise MossworkError(
                            ErrorCode.MODEL_PRICING_MISSING,
                            "historical price or billing policy cannot be verified",
                            details={"usage_log_id": usage_log_id, "reason": "legacy_review"},
                        )
                if price is None:
                    raise MossworkError(
                        ErrorCode.MODEL_PRICING_MISSING,
                        "model pricing missing",
                        details={"model": entry["model"], "usage_log_id": usage_log_id},
                    )
                capture_usage_price(conn, usage_log_id, str(entry["model"]), price)
    with db.transaction() as conn:
        lock_wallet(conn, owner)
        row = conn.execute(
            """SELECT s.*, u.uncached_input_tokens, u.cache_read_tokens, u.cache_write_tokens, u.output_tokens
               FROM credit_usage_settlements s JOIN usage_log u ON u.id=s.usage_log_id
               WHERE s.usage_log_id=?""",
            (usage_log_id,),
        ).fetchone()
        if row["status"] == "settled":
            return 0
        pricing = (
            ModelPricingRow.from_snapshot(row["pricing_snapshot"])
            if row["pricing_snapshot"]
            else ModelPricingRow(
                id=int(row["pricing_id"]),
                model_ref=str(row["model_ref"]),
                input_micro_cny_per_1m=int(row["input_rate"]),
                cache_read_micro_cny_per_1m=int(row["cache_read_rate"]),
                cache_write_micro_cny_per_1m=int(row["cache_write_rate"]),
                output_micro_cny_per_1m=int(row["output_rate"]),
                effective_from=int(entry["ts"]),
                enabled=True,
            )
        )
        cost = calculate_usage_micro_cny(
            uncached_input_tokens=int(row["uncached_input_tokens"]),
            cache_read_tokens=int(row["cache_read_tokens"]),
            cache_write_tokens=int(row["cache_write_tokens"]),
            output_tokens=int(row["output_tokens"]),
            pricing=pricing,
        )
        measured = {
            key: int(row[key])
            for key in (
                "uncached_input_tokens",
                "cache_read_tokens",
                "cache_write_tokens",
                "output_tokens",
            )
        }
        basis = _cost_micro(pricing=pricing, **measured)
        expire_due_grants(conn, owner, ts)
        taken = fefo_debit(
            conn,
            user_id=owner,
            amount=cost,
            kind="consume",
            now=ts,
            usage_log_id=usage_log_id,
            model_ref=pricing.model_ref,
            pricing_id=pricing.id,
            allow_partial=True,
            dialect=db.dialect,
            cost_micro_cny=basis,
            meta=usage_snapshot(pricing, measured),
        )
        conn.execute(
            """UPDATE credit_usage_settlements SET status='settled', cost_micro_cny=?,
                        charged_micro_cny=?, settled_at=?, last_error=NULL WHERE usage_log_id=?""",
            (cost, taken, ts, usage_log_id),
        )
        conn.execute(
            "UPDATE usage_log SET billing_status='settled',billing_error=NULL,sell_micro_cny=?,cost_micro_cny=?,pricing_id=? WHERE id=?",
            (cost, basis, pricing.id, usage_log_id),
        )
        conn.execute(
            """UPDATE credit_holds SET status='settled', settled_micro_cny=?, pricing_id=?, closed_at=?,last_error=NULL
               WHERE usage_log_id=? AND kind='legacy_usage' AND status='settlement_failed'""",
            (cost, pricing.id, ts, usage_log_id),
        )
        return taken


def retry_pending_usage(db: DatabasePool, limit: int = 200) -> int:
    """Retry captured prices; unpriced or unverifiable usage stays visible for review."""
    with db.connect() as conn:
        ids = conn.execute(
            """SELECT s.usage_log_id FROM credit_usage_settlements s
               WHERE s.status IN ('pending','missing_price') AND NOT EXISTS (
                 SELECT 1 FROM credit_holds h WHERE h.usage_log_id=s.usage_log_id AND h.kind='legacy_usage')
               ORDER BY COALESCE(s.last_attempt_at,0),s.usage_log_id LIMIT ?""",
            (limit,),
        ).fetchall()
    completed = 0
    for row in ids:
        usage_id = int(row["usage_log_id"])
        try:
            settle_usage(db, usage_log_id=usage_id)
            completed += 1
        except Exception:
            logger.exception("credit settlement retry failed usage_log_id=%s", usage_id)
    return completed


def settle_plugin_call(
    db: DatabasePool, *, user_id: int, plugin: str, now: int | None = None
) -> int:
    ref = plugin if plugin.startswith(PLUGIN_PREFIX) else f"{PLUGIN_PREFIX}{plugin}"
    ts = now if now is not None else now_ts()
    with db.transaction() as conn:
        if not credit_billing_enabled(conn, user_id):
            return 0
        pricing = lookup_pricing(conn, ref, ts)
        price = 0 if pricing is None else plugin_unit_micro(pricing)
        if pricing is None or price <= 0:
            return 0
        lock_account(conn, user_id, ts, db.dialect)
        expire_due_grants(conn, user_id, ts)
        available, status, _reserved, _debt = spendable_micro(conn, user_id, ts)
        if status == "frozen":
            raise MossworkError(ErrorCode.CREDIT_ACCOUNT_FROZEN, "credit account frozen")
        if available < price:
            code = (
                ErrorCode.CREDIT_EXHAUSTED
                if available < min_balance_micro()
                else ErrorCode.CREDIT_HOLD_INSUFFICIENT
            )
            raise MossworkError(
                code,
                "token credit exhausted",
                details={"required_micro_cny": price, "available_micro_cny": available},
            )
        conn.execute(
            f"""
            SELECT id FROM credit_grants
            WHERE user_id = ? AND expired_at IS NULL AND remaining_micro_cny > 0
            {for_update(db.dialect)}
            """,
            (user_id,),
        ).fetchall()
        fefo_debit(
            conn,
            user_id=user_id,
            amount=price,
            kind="consume",
            now=ts,
            model_ref=ref,
            pricing_id=pricing.id,
            meta={"plugin": plugin, "per_call": True},
            allow_partial=False,
            dialect=db.dialect,
        )
        return price


def manual_adjust(
    db: DatabasePool,
    *,
    user_id: int,
    delta_micro: int,
    valid_days: int,
    reason: str,
    actor: str,
    now: int | None = None,
    campaign_id: int | None = None,
    bucket: str | None = None,
    idempotency_key: str | None = None,
    transaction: Any | None = None,
) -> dict[str, int]:
    ts = now if now is not None else now_ts()
    if bucket == "paid":
        raise MossworkError(
            ErrorCode.ADJUST_BUCKET_FORBIDDEN,
            "paid balance must be created by a recharge order",
            status=400,
        )
    if delta_micro == 0:
        raise MossworkError(
            ErrorCode.CREDIT_ADJUST_ZERO, "adjustment amount must not be zero", status=400
        )
    with db.transaction() if transaction is None else nullcontext(transaction) as conn:
        lock_account(conn, user_id, ts, db.dialect)
        if idempotency_key:
            prior = _adjust_replay(conn, user_id, idempotency_key, delta_micro)
            if prior is not None:
                return prior
        user = conn.execute("SELECT id FROM users WHERE id = ?", (user_id,)).fetchone()
        if user is None:
            raise MossworkError(ErrorCode.NOT_FOUND, "user not found")
        expire_due_grants(conn, user_id, ts)
        if (
            campaign_id is not None
            and conn.execute("SELECT 1 FROM promo_campaigns WHERE id=?", (campaign_id,)).fetchone()
            is None
        ):
            raise MossworkError(ErrorCode.NOT_FOUND, "campaign not found")
        if delta_micro > 0:
            if valid_days <= 0:
                raise MossworkError(
                    ErrorCode.CREDIT_ADJUST_VALID_DAYS,
                    "valid days must be a positive integer",
                    status=400,
                )
            if campaign_id is None:
                campaigns = conn.execute(
                    """SELECT campaign_id FROM promo_vouchers WHERE claimed_by_user_id=?
                       UNION SELECT campaign_id FROM credit_grants WHERE user_id=? AND campaign_id IS NOT NULL""",
                    (user_id, user_id),
                ).fetchall()
                if len(campaigns) > 1:
                    raise MossworkError(
                        ErrorCode.FORBIDDEN,
                        "select a campaign for this adjustment",
                        status=422,
                        details={"reason": "campaign_id_required"},
                    )
                if campaigns:
                    campaign_id = int(campaigns[0]["campaign_id"])
            grant_credit(
                conn,
                user_id=user_id,
                amount=delta_micro,
                expires_at=ts + valid_days * 86400,
                source="manual_adjust",
                kind="adjust",
                campaign_id=campaign_id,
                now=ts,
                meta={"reason": reason, "actor": actor},
                bucket=bucket or "comp",
                dialect=db.dialect,
            )
            applied = delta_micro
        else:
            applied = fefo_debit(
                conn,
                user_id=user_id,
                amount=-delta_micro,
                kind="adjust",
                campaign_id=campaign_id,
                now=ts,
                meta={"reason": reason, "actor": actor},
                allow_partial=adjust_allows_partial(),
                dialect=db.dialect,
                bucket=bucket,
            )
            applied = -applied
        conn.execute(
            "INSERT INTO audit_log(ts, actor, action, target, payload) VALUES (?, ?, ?, ?, ?)",
            (
                ts,
                actor,
                "credits.adjust",
                str(user_id),
                json.dumps(
                    {
                        "campaign_id": campaign_id,
                        "requested_micro_cny": delta_micro,
                        "applied_micro_cny": applied,
                        "delta_micro_cny": applied,
                        "reason": reason,
                        **({"idempotency_key": idempotency_key} if idempotency_key else {}),
                        **({"bucket": bucket} if bucket else {}),
                    },
                    ensure_ascii=False,
                ),
            ),
        )
        available, _status, _reserved, _debt = spendable_micro(conn, user_id, ts)
        return {
            "applied_micro_cny": applied,
            "available_micro_cny": available,
        }


def _adjust_replay(conn: Any, user_id: int, key: str, delta_micro: int) -> dict[str, int] | None:
    rows = conn.execute(
        """
        SELECT payload FROM audit_log
        WHERE action = 'credits.adjust' AND target = ?
        ORDER BY ts DESC
        LIMIT 30
        """,
        (str(user_id),),
    ).fetchall()
    for row in rows:
        try:
            payload = json.loads(row["payload"] or "{}")
        except json.JSONDecodeError:
            continue
        if payload.get("idempotency_key") != key:
            continue
        if int(payload.get("delta_micro_cny") or 0) != delta_micro:
            raise MossworkError(
                ErrorCode.IDEMPOTENCY_CONFLICT,
                "idempotency key was used with different parameters",
                status=409,
            )
        available, _status, _reserved, _debt = spendable_micro(conn, user_id)
        return {"applied_micro_cny": delta_micro, "available_micro_cny": available}
    return None


def wallet_summary(
    db: DatabasePool,
    user_id: int,
    now: int | None = None,
    *,
    view: Literal["full", "balance", "badge"] = "full",
) -> dict[str, Any]:
    ts = now if now is not None else now_ts()
    with db.transaction() as conn:
        enabled = credit_billing_enabled(conn, user_id)
        expire_due_grants(conn, user_id, ts)
        buckets = _bucket_totals(conn, user_id)
        total_remaining = sum(b["remaining_micro_cny"] for b in buckets)
        available, status, reserved, debt = spendable_micro(conn, user_id, ts)
        # Plugin allocations are already deducted from spendable grants.
        reserved += reserved_plugin_micro(conn, user_id)
        threshold = conn.execute(
            "SELECT low_balance_threshold_micro_cny FROM credit_accounts WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        raw_threshold = None if threshold is None else threshold["low_balance_threshold_micro_cny"]
        result: dict[str, Any] = {
            "billing_enabled": enabled,
            "available_micro_cny": available,
            "available_cny": format_cny(available),
            "total_remaining_micro_cny": total_remaining,
            "display_cny": format_cny(total_remaining - debt),
            "reserved_micro_cny": reserved,
            "debt_micro_cny": debt,
            "account_status": status,
            "low_balance_alert": raw_threshold is not None and available < int(raw_threshold),
            "buckets": buckets,
        }
        if view == "balance":
            return result
        if view == "full":
            totals = conn.execute(
                """
            SELECT COALESCE(SUM(CASE WHEN delta_micro_cny>0 AND kind IN ('redeem','adjust','topup','bonus')
                THEN delta_micro_cny ELSE 0 END),0),
                COALESCE(SUM(CASE WHEN kind='consume' AND delta_micro_cny<0
                THEN -delta_micro_cny ELSE 0 END),0)
            FROM credit_ledger WHERE user_id=?
            """,
                (user_id,),
            ).fetchone()
            result.update(
                total_granted_cny=format_cny(int(totals[0])),
                total_consumed_cny=format_cny(int(totals[1])),
            )
        grants = conn.execute(
            """
            SELECT id, remaining_micro_cny, expires_at, source, campaign_id, bucket
            FROM credit_grants
            WHERE user_id = ? AND expired_at IS NULL AND remaining_micro_cny > 0
            ORDER BY expires_at ASC, id ASC
            """
            + (" LIMIT 1" if view == "badge" else ""),
            (user_id,),
        ).fetchall()
        pending = conn.execute(
            """
            SELECT v.voucher_code, c.name, c.amount_micro_cny
            FROM promo_vouchers v
            JOIN promo_campaigns c ON c.id = v.campaign_id
            WHERE v.claimed_by_user_id = ? AND v.status = 'claimed'
            ORDER BY v.claimed_at DESC, v.id DESC
            """,
            (user_id,),
        ).fetchall()
    return {
        **result,
        "pending_vouchers": [
            {
                "voucher_code": str(row["voucher_code"]),
                "campaign_name": str(row["name"]),
                "amount_cny": format_cny(int(row["amount_micro_cny"])),
            }
            for row in pending
        ],
        "active_grants": [
            {
                "id": int(row["id"]),
                "remaining_cny": format_cny(int(row["remaining_micro_cny"])),
                "remaining_micro_cny": int(row["remaining_micro_cny"]),
                "expires_at": int(row["expires_at"]),
                "source": str(row["source"]),
                "bucket": str(row["bucket"]) if row["bucket"] is not None else "promo",
                "expires_label": (
                    "长期有效" if int(row["expires_at"]) >= PAID_EXPIRES_AT else None
                ),
            }
            for row in grants
        ],
    }


def upsert_pricing(
    db: DatabasePool,
    *,
    model_ref: str,
    input_micro: int,
    output_micro: int,
    cache_read_micro: int | None,
    cache_write_micro: int | None,
    effective_from: int,
    enabled: bool,
    actor_id: int,
    effective_to: int | None = None,
    cost_input_micro: int | None = None,
    cost_output_micro: int | None = None,
    cost_cache_read_micro: int | None = None,
    cost_cache_write_micro: int | None = None,
    unit: str = "token_1m",
    unit_price_micro: int | None = None,
    cost_unit_price_micro: int | None = None,
    hold_cap_micro: int | None = None,
    currency_note: str | None = None,
    version_note: str | None = None,
    override_reason: str | None = None,
    cost_updates: dict[str, int | None] | None = None,
    can_edit_costs: bool = True,
) -> dict[str, Any]:
    ts = now_ts()
    model_ref = model_ref.strip()
    if not model_ref:
        raise MossworkError(ErrorCode.RECHARGE_STATE_INVALID, "empty model reference", status=422)
    if model_ref == "plugin:voice":
        raise MossworkError(
            ErrorCode.PRICING_VERSION_LOCKED,
            "plugin:voice is split into plugin:asr and plugin:tts",
            status=409,
        )
    if model_ref.startswith(PLUGIN_PREFIX):
        rate = input_micro if unit_price_micro is None else unit_price_micro
        if enabled and rate <= 0:
            raise MossworkError(
                ErrorCode.RECHARGE_STATE_INVALID,
                "enabled plugin requires a positive rate",
                status=422,
                details={"billing_issue": "plugin_rate"},
            )
        unit_price_micro = rate
        unit = "second" if model_ref == "plugin:video" else "call"
    if effective_to is not None and effective_to <= effective_from:
        raise MossworkError(ErrorCode.RECHARGE_STATE_INVALID, "invalid price window", status=422)
    with db.transaction() as conn:
        if db.dialect == "postgresql":
            # Serialize even the first insert for a new effective date.
            conn.execute("SELECT pg_advisory_xact_lock(hashtext(?))", ("pricing/" + model_ref,))
        current = conn.execute(
            "SELECT * FROM model_pricing WHERE model_ref=? AND effective_from=?"
            + for_update(db.dialect),
            (model_ref, effective_from),
        ).fetchone()
        if current is not None and current["locked_at"] is not None:
            raise MossworkError(
                ErrorCode.PRICING_VERSION_LOCKED,
                "pricing version is locked",
                status=409,
            )
        if cost_updates is not None:
            # Omitted costs inherit from the target version, including scheduled
            # and disabled rows. Explicit null is a finance-only clear.
            prior = (
                ModelPricingRow.from_row(current)
                if current is not None
                else lookup_pricing(conn, model_ref, effective_from)
            )

            def cost(field: str) -> int | None:
                suffix = "" if field == "unit_price" else "_per_1m"
                previous = getattr(prior, f"cost_{field}_micro_cny{suffix}", None)
                value = cost_updates.get(field, previous)
                if value != previous and not can_edit_costs:
                    raise MossworkError(ErrorCode.FORBIDDEN, "billing.finance", status=403)
                return value

            cost_input_micro = cost("input")
            cost_output_micro = cost("output")
            cost_cache_read_micro = cost("cache_read")
            cost_cache_write_micro = cost("cache_write")
            cost_unit_price_micro = cost("unit_price")
            if cache_read_micro is None:
                cache_read_micro = prior.cache_read_micro_cny_per_1m if prior else 0
            if cache_write_micro is None:
                cache_write_micro = prior.cache_write_micro_cny_per_1m if prior else 0
        _reject_below_cost(
            sell=(input_micro, output_micro, cache_read_micro, cache_write_micro, unit_price_micro),
            cost=(
                cost_input_micro,
                cost_output_micro,
                cost_cache_read_micro,
                cost_cache_write_micro,
                cost_unit_price_micro,
            ),
            override_reason=override_reason,
        )
        next_version = conn.execute(
            "SELECT MIN(effective_from) FROM model_pricing WHERE model_ref=? AND effective_from>?",
            (model_ref, effective_from),
        ).fetchone()[0]
        if next_version is not None and (effective_to is None or effective_to > next_version):
            effective_to = int(next_version)
        if current is None:
            conn.execute(
                """
                UPDATE model_pricing
                SET effective_to = ?
                WHERE model_ref = ? AND (effective_to IS NULL OR effective_to>?) AND effective_from < ?
                """,
                (effective_from, model_ref, effective_from, effective_from),
            )
        conn.execute(
            """
            INSERT INTO model_pricing(
              model_ref, input_micro_cny_per_1m, output_micro_cny_per_1m,
              cache_read_micro_cny_per_1m, cache_write_micro_cny_per_1m,
              effective_from, enabled, updated_by, created_at, updated_at,
              effective_to, cost_input_micro_cny_per_1m, cost_output_micro_cny_per_1m,
              cost_cache_read_micro_cny_per_1m, cost_cache_write_micro_cny_per_1m,
              unit, unit_price_micro_cny, cost_unit_price_micro_cny, hold_cap_micro_cny, currency_note, version_note
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(model_ref, effective_from) DO UPDATE SET
              input_micro_cny_per_1m = excluded.input_micro_cny_per_1m,
              output_micro_cny_per_1m = excluded.output_micro_cny_per_1m,
              cache_read_micro_cny_per_1m = excluded.cache_read_micro_cny_per_1m,
              cache_write_micro_cny_per_1m = excluded.cache_write_micro_cny_per_1m,
              enabled = excluded.enabled,
              updated_by = excluded.updated_by,
              updated_at = excluded.updated_at,
              effective_to = excluded.effective_to,
              cost_input_micro_cny_per_1m = excluded.cost_input_micro_cny_per_1m,
              cost_output_micro_cny_per_1m = excluded.cost_output_micro_cny_per_1m,
              cost_cache_read_micro_cny_per_1m = excluded.cost_cache_read_micro_cny_per_1m,
              cost_cache_write_micro_cny_per_1m = excluded.cost_cache_write_micro_cny_per_1m,
              unit = excluded.unit,
              unit_price_micro_cny = excluded.unit_price_micro_cny,
              cost_unit_price_micro_cny = excluded.cost_unit_price_micro_cny,
              hold_cap_micro_cny = excluded.hold_cap_micro_cny,
              currency_note = excluded.currency_note,
              version_note = excluded.version_note
            WHERE model_pricing.locked_at IS NULL
            """,
            (
                model_ref,
                input_micro,
                output_micro,
                cache_read_micro,
                cache_write_micro,
                effective_from,
                1 if enabled else 0,
                actor_id,
                ts,
                ts,
                effective_to,
                cost_input_micro,
                cost_output_micro,
                cost_cache_read_micro,
                cost_cache_write_micro,
                unit,
                unit_price_micro,
                cost_unit_price_micro,
                hold_cap_micro,
                currency_note,
                version_note or override_reason,
            ),
        )
        if override_reason:
            conn.execute(
                "INSERT INTO audit_log(ts, actor, action, target, payload) VALUES (?, ?, ?, ?, ?)",
                (
                    ts,
                    str(actor_id),
                    "credits.pricing.override",
                    model_ref,
                    json.dumps({"reason": override_reason}, ensure_ascii=False),
                ),
            )
    return {"model_ref": model_ref, "effective_from": effective_from}


def _reject_below_cost(
    *,
    sell: tuple[int | None, ...],
    cost: tuple[int | None, ...],
    override_reason: str | None,
) -> None:
    for price, basis in zip(sell, cost, strict=False):
        if price is None or basis is None:
            continue
        if price < basis and not (override_reason or "").strip():
            raise MossworkError(
                ErrorCode.PRICING_BELOW_COST,
                "price is below cost",
                status=422,
            )


def list_pricing(
    db: DatabasePool,
    *,
    model_ref: str | None = None,
    compact: bool = False,
    page: int | None = None,
) -> list[dict[str, Any]]:
    current = now_ts()
    where = "WHERE model_ref=?" if model_ref is not None else ""
    params: tuple[Any, ...] = () if model_ref is None else (model_ref,)
    sql = f"SELECT * FROM model_pricing {where}"
    if compact:
        # Preserve both the live edit target and the latest scheduled/disabled entry.
        sql = f"""WITH heads AS (
            SELECT model_ref,MAX(effective_from) AS newest,
                MAX(CASE WHEN effective_from<=? AND (effective_to IS NULL OR effective_to>?)
                    THEN effective_from END) AS live
            FROM model_pricing {where} GROUP BY model_ref)
            SELECT p.* FROM heads h JOIN model_pricing p
                ON p.model_ref=h.model_ref AND p.effective_from IN (h.newest,h.live)"""
        params = (current, current, *params)
    sql += " ORDER BY model_ref, effective_from DESC"
    if page is not None:
        sql += " LIMIT 10 OFFSET ?"
        params = (*params, (page - 1) * 10)
    with db.connect() as conn:
        rows = conn.execute(sql, params).fetchall()
    latest: dict[str, int] = {}
    for row in rows:
        if row["effective_from"] <= current and (
            row["effective_to"] is None or current < row["effective_to"]
        ):
            latest.setdefault(row["model_ref"], row["id"])
    return [
        {
            "id": int(row["id"]),
            "model_ref": str(row["model_ref"]),
            "input_cny_per_1m": format_precise_cny(int(row["input_micro_cny_per_1m"])),
            "output_cny_per_1m": format_precise_cny(int(row["output_micro_cny_per_1m"])),
            "cache_read_cny_per_1m": format_precise_cny(int(row["cache_read_micro_cny_per_1m"])),
            "cache_write_cny_per_1m": format_precise_cny(int(row["cache_write_micro_cny_per_1m"])),
            "input_micro_cny_per_1m": int(row["input_micro_cny_per_1m"]),
            "output_micro_cny_per_1m": int(row["output_micro_cny_per_1m"]),
            "cache_read_micro_cny_per_1m": int(row["cache_read_micro_cny_per_1m"]),
            "cache_write_micro_cny_per_1m": int(row["cache_write_micro_cny_per_1m"]),
            "effective_from": int(row["effective_from"]),
            "effective_to": _cell(row, "effective_to"),
            "active": bool(row["enabled"])
            and latest.get(row["model_ref"]) == row["id"]
            and (
                not row["model_ref"].startswith(PLUGIN_PREFIX)
                or plugin_unit_micro(ModelPricingRow.from_row(row)) > 0
            ),
            "enabled": bool(row["enabled"]),
            "per_call": str(row["model_ref"]).startswith(PLUGIN_PREFIX)
            and row["model_ref"] != "plugin:video",
            "unit": str(_cell(row, "unit", "token_1m")),
            "locked_at": _cell(row, "locked_at"),
            "currency_note": _cell(row, "currency_note"),
            "version_note": _cell(row, "version_note"),
            **{
                f"cost_{name}_cny_per_1m": None
                if row[f"cost_{name}_micro_cny_per_1m"] is None
                else format_precise_cny(int(row[f"cost_{name}_micro_cny_per_1m"]))
                for name in ("input", "output", "cache_read", "cache_write")
            },
            "unit_price_cny": (
                None
                if _cell(row, "unit_price_micro_cny") is None
                else format_precise_cny(int(_cell(row, "unit_price_micro_cny")))
            ),
            "cost_unit_price_cny": (
                None
                if _cell(row, "cost_unit_price_micro_cny") is None
                else format_precise_cny(int(_cell(row, "cost_unit_price_micro_cny")))
            ),
            "hold_cap_cny": (
                None
                if _cell(row, "hold_cap_micro_cny") is None
                else format_precise_cny(int(_cell(row, "hold_cap_micro_cny")))
            ),
        }
        for row in rows
    ]


def _ledger_metadata(raw: str | None) -> dict[str, Any]:
    meta: dict[str, Any] = json.loads(raw or "{}")
    rates = meta.get("rates")
    if isinstance(rates, dict):
        meta["rates"] = {k: v for k, v in rates.items() if not k.startswith("cost_")}
    meta.pop("operation_key", None)
    return meta


def ledger_page(
    db: DatabasePool,
    user_id: int,
    *,
    page: int,
    page_size: int,
    kind: str,
    bucket: str | None = None,
    start: int | None = None,
    end: int | None = None,
) -> dict[str, Any]:
    # Older refunds only recorded their id in meta_json. Keep the accounting
    # kind unchanged and classify each movement by its own payout method.
    legacy_id = (
        "CAST(l.meta_json::json->>'refund_id' AS BIGINT)"
        if db.dialect == "postgresql"
        else "json_extract(l.meta_json, '$.refund_id')"
    )
    source = f"""credit_ledger l LEFT JOIN credit_refunds r
        ON r.id = CASE WHEN l.kind='refund' THEN COALESCE(l.refund_id, {legacy_id}) END
        AND r.user_id=l.user_id"""
    display_kind = "CASE WHEN r.payout_method='reversal' THEN 'reversal' ELSE l.kind END"
    where = "l.user_id = ?"
    params: list[Any] = [user_id]
    if start is not None:
        where += " AND l.created_at >= ?"
        params.append(start)
    if end is not None:
        where += " AND l.created_at < ?"
        params.append(end)
    if kind in {"refund", "reversal"}:
        where += f" AND l.kind='refund' AND {display_kind} = ?"
        params.append(kind)
    elif kind != "all":
        where += " AND l.kind = ?"
        params.append(kind)
    if bucket:
        where += " AND l.bucket = ?"
        params.append(bucket)
    offset = (page - 1) * page_size
    with db.connect() as conn:
        count_source = source if kind in {"refund", "reversal"} else "credit_ledger l"
        total = int(
            conn.execute(
                f"SELECT COUNT(*) AS n FROM {count_source} WHERE {where}", params
            ).fetchone()["n"]
        )
        rows = conn.execute(
            f"""
            SELECT l.*, {display_kind} AS display_kind FROM {source}
            WHERE {where}
            ORDER BY l.created_at DESC, l.id DESC
            LIMIT ? OFFSET ?
            """,
            (*params, page_size, offset),
        ).fetchall()
        metadata = [_ledger_metadata(row["meta_json"]) for row in rows]
        numbers = [
            meta["order_no"]
            for row, meta in zip(rows, metadata, strict=True)
            if row["kind"] == "topup" and meta.get("order_no")
        ]
        if numbers:
            marks = ",".join("?" for _ in numbers)
            sources = {
                r["order_no"]: r
                for r in conn.execute(
                    f"SELECT order_no,channel,method FROM recharge_orders WHERE user_id=? AND order_no IN ({marks})",
                    (user_id, *numbers),
                )
            }
            for row, meta in zip(rows, metadata, strict=True):
                if row["kind"] == "topup" and (order := sources.get(meta.get("order_no"))):
                    meta.update(channel=order["channel"], method=order["method"])
    return {
        "page": page,
        "page_size": page_size,
        "total": total,
        "items": [
            {
                "id": int(row["id"]),
                "kind": str(row["display_kind"]),
                "bucket": row["bucket"],
                "delta_micro_cny": int(row["delta_micro_cny"]),
                "delta_cny": format_cny(int(row["delta_micro_cny"])),
                "balance_after_cny": format_cny(int(row["balance_after_micro_cny"])),
                "model_ref": row["model_ref"],
                "meta": meta,
                "created_at": int(row["created_at"]),
            }
            for row, meta in zip(rows, metadata, strict=True)
        ],
    }
