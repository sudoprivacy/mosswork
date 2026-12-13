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
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal

from octop.infra.db.pool import DatabasePool
from octop.infra.db.repos._base import now_ts
from octop.infra.db.repos.credit_usage import POLICY_CREDIT_BILLING as POLICY_CREDIT_BILLING
from octop.infra.db.repos.credit_usage import ModelPricingRow as ModelPricingRow
from octop.infra.db.repos.credit_usage import capture_usage_price
from octop.infra.db.repos.credit_usage import credit_billing_enabled as credit_billing_enabled
from octop.infra.db.repos.credit_usage import lookup_exact_pricing as lookup_exact_pricing
from octop.infra.db.repos.credit_usage import lookup_pricing as lookup_pricing
from octop.infra.errors import ErrorCode, MossworkError

logger = logging.getLogger(__name__)

MIN_BALANCE_MICRO = 50_000
PLUGIN_PREFIX = "plugin:"

LedgerKind = Literal["redeem", "consume", "expire", "adjust"]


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
    if pricing.model_ref.startswith(PLUGIN_PREFIX):
        return pricing.input_micro_cny_per_1m if pricing.input_micro_cny_per_1m > 0 else 0
    numerator = (
        max(0, uncached_input_tokens) * pricing.input_micro_cny_per_1m
        + max(0, cache_read_tokens) * pricing.cache_read_micro_cny_per_1m
        + max(0, cache_write_tokens) * pricing.cache_write_micro_cny_per_1m
        + max(0, output_tokens) * pricing.output_micro_cny_per_1m
    )
    if numerator == 0:
        return 0
    return (numerator + 999_999) // 1_000_000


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


def available_grants(
    conn: Any, user_id: int, now: int, *, campaign_id: int | None = None
) -> list[Any]:
    scope = "" if campaign_id is None else " AND g.campaign_id=?"
    params = (user_id, now) if campaign_id is None else (user_id, now, campaign_id)
    return list(
        conn.execute(
            f"""SELECT g.id, g.campaign_id, g.expires_at, g.source, g.remaining_micro_cny - {RESERVED_MICRO_CNY_SQL} AS available_micro_cny
            FROM credit_grants g WHERE g.user_id=? AND g.expires_at>? AND g.expired_at IS NULL
            AND g.remaining_micro_cny>0 {scope} ORDER BY g.expires_at,g.id""",
            params,
        ).fetchall()
    )


def spendable_remaining(conn: Any, user_id: int, now: int) -> int:
    return sum(int(g["available_micro_cny"]) for g in available_grants(conn, user_id, now))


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
        f"""SELECT g.id, g.campaign_id, g.remaining_micro_cny, {RESERVED_MICRO_CNY_SQL} AS held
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
        available = spendable_remaining(conn, user_id, ts)
        if available < min_balance_micro():
            error = MossworkError(
                ErrorCode.CREDIT_EXHAUSTED,
                "token credit exhausted",
                details={
                    "available_micro_cny": available,
                    "minimum_micro_cny": min_balance_micro(),
                },
            )
        elif model_ref and lookup_pricing(conn, model_ref, ts) is None:
            error = MossworkError(
                ErrorCode.MODEL_PRICING_MISSING,
                "model pricing missing",
                details={"model": model_ref},
            )
    if error is not None:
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
) -> None:
    conn.execute(
        """
        INSERT INTO credit_ledger(
          user_id, grant_id, campaign_id, usage_log_id, kind,
          delta_micro_cny, balance_after_micro_cny, model_ref, pricing_id,
          meta_json, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
        ),
    )


def fefo_debit(
    conn: Any,
    *,
    user_id: int,
    amount: int,
    kind: Literal["consume", "adjust"],
    now: int,
    usage_log_id: int | None = None,
    model_ref: str | None = None,
    pricing_id: int | None = None,
    meta: dict[str, Any] | None = None,
    allow_partial: bool = False,
    dialect: str = "sqlite",
    campaign_id: int | None = None,
) -> int:
    """Debit ``amount`` micro-CNY in expires_at, id order. Returns the amount taken."""
    if amount <= 0:
        return 0
    lock_wallet(conn, user_id)
    if usage_log_id is not None:
        existing = conn.execute(
            "SELECT 1 FROM credit_ledger WHERE usage_log_id = ? LIMIT 1",
            (usage_log_id,),
        ).fetchone()
        if existing is not None:
            return 0
    rows = available_grants(conn, user_id, now, campaign_id=campaign_id)
    need = amount
    taken = 0
    parts: list[tuple[Any, int]] = []
    for row in rows:
        if need <= 0:
            break
        have = int(row["available_micro_cny"])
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
            balance_after=_active_remaining(conn, user_id),
            model_ref=model_ref,
            pricing_id=pricing_id,
            meta=entry_meta,
            now=now,
        )
    if not parts:
        if kind == "adjust":
            base_meta.update(requested_micro_cny=-amount, applied_micro_cny=0)
        else:
            base_meta["overflow_micro_cny"] = overflow
        _insert_ledger(
            conn,
            user_id=user_id,
            grant_id=None,
            campaign_id=campaign_id,
            usage_log_id=usage_log_id,
            kind=kind,
            delta=0,
            balance_after=_active_remaining(conn, user_id),
            model_ref=model_ref,
            pricing_id=pricing_id,
            meta=base_meta,
            now=now,
        )
    return taken


def grant_credit(
    conn: Any,
    *,
    user_id: int,
    amount: int,
    expires_at: int,
    source: Literal["voucher", "manual_adjust"],
    kind: Literal["redeem", "adjust"],
    now: int,
    campaign_id: int | None = None,
    voucher_id: int | None = None,
    meta: dict[str, Any] | None = None,
) -> int:
    if amount <= 0:
        raise MossworkError(ErrorCode.FORBIDDEN, "credit amount must be positive", status=400)
    expire_due_grants(conn, user_id, now)
    grant_id = conn.execute(
        """
        INSERT INTO credit_grants(
          user_id, campaign_id, voucher_id, source, initial_micro_cny,
          remaining_micro_cny, expires_at, expired_at, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?)
        RETURNING id
        """,
        (user_id, campaign_id, voucher_id, source, amount, amount, expires_at, now),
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
        balance_after=_active_remaining(conn, user_id),
        model_ref=None,
        pricing_id=None,
        meta=meta or {},
        now=now,
    )
    return new_id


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
            """SELECT s.status, u.user_id, u.ts, u.model FROM usage_log u
               LEFT JOIN credit_usage_settlements s ON u.id=s.usage_log_id WHERE u.id=?""",
            (usage_log_id,),
        ).fetchone()
    if entry is None:
        raise MossworkError(ErrorCode.NOT_FOUND, "usage record not found")
    owner = int(entry["user_id"])
    if user_id is not None and owner != user_id:
        raise MossworkError(ErrorCode.FORBIDDEN, "usage owner mismatch")
    if entry["status"] in (None, "settled"):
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
        pricing = ModelPricingRow(
            id=int(row["pricing_id"]),
            model_ref=str(row["model_ref"]),
            input_micro_cny_per_1m=int(row["input_rate"]),
            cache_read_micro_cny_per_1m=int(row["cache_read_rate"]),
            cache_write_micro_cny_per_1m=int(row["cache_write_rate"]),
            output_micro_cny_per_1m=int(row["output_rate"]),
            effective_from=int(entry["ts"]),
            enabled=True,
        )
        cost = calculate_usage_micro_cny(
            uncached_input_tokens=int(row["uncached_input_tokens"]),
            cache_read_tokens=int(row["cache_read_tokens"]),
            cache_write_tokens=int(row["cache_write_tokens"]),
            output_tokens=int(row["output_tokens"]),
            pricing=pricing,
        )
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
        )
        conn.execute(
            """UPDATE credit_usage_settlements SET status='settled', cost_micro_cny=?,
                        charged_micro_cny=?, settled_at=?, last_error=NULL WHERE usage_log_id=?""",
            (cost, taken, ts, usage_log_id),
        )
        return taken


def retry_pending_usage(db: DatabasePool, limit: int = 200) -> int:
    """Retry captured prices; unpriced or unverifiable usage stays visible for review."""
    with db.connect() as conn:
        ids = conn.execute(
            "SELECT usage_log_id FROM credit_usage_settlements WHERE status='pending' "
            "ORDER BY COALESCE(last_attempt_at,0),usage_log_id LIMIT ?",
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
        if pricing is None or pricing.input_micro_cny_per_1m <= 0:
            return 0
        expire_due_grants(conn, user_id, ts)
        if spendable_remaining(conn, user_id, ts) < pricing.input_micro_cny_per_1m:
            raise MossworkError(ErrorCode.CREDIT_EXHAUSTED, "token credit exhausted")
        fefo_debit(
            conn,
            user_id=user_id,
            amount=pricing.input_micro_cny_per_1m,
            kind="consume",
            now=ts,
            model_ref=ref,
            pricing_id=pricing.id,
            meta={"plugin": plugin, "per_call": True},
            allow_partial=False,
            dialect=db.dialect,
        )
        return pricing.input_micro_cny_per_1m


def manual_adjust(
    db: DatabasePool,
    *,
    user_id: int,
    delta_micro: int,
    valid_days: int,
    reason: str,
    actor: str,
    campaign_id: int | None = None,
    now: int | None = None,
) -> dict[str, int]:
    ts = now if now is not None else now_ts()
    if delta_micro == 0:
        raise MossworkError(
            ErrorCode.CREDIT_ADJUST_ZERO, "adjustment amount must not be zero", status=400
        )
    with db.transaction() as conn:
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
                campaign_id=campaign_id,
                kind="adjust",
                now=ts,
                meta={"reason": reason, "actor": actor},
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
                        "requested_micro_cny": delta_micro,
                        "applied_micro_cny": applied,
                        "delta_micro_cny": applied,
                        "reason": reason,
                        "campaign_id": campaign_id,
                    },
                    ensure_ascii=False,
                ),
            ),
        )
        return {
            "applied_micro_cny": applied,
            "available_micro_cny": spendable_remaining(conn, user_id, ts),
        }


def wallet_summary(db: DatabasePool, user_id: int, now: int | None = None) -> dict[str, Any]:
    ts = now if now is not None else now_ts()
    with db.transaction() as conn:
        enabled = credit_billing_enabled(conn, user_id)
        expire_due_grants(conn, user_id, ts)
        available = spendable_remaining(conn, user_id, ts)
        granted = conn.execute(
            """
            SELECT COALESCE(SUM(delta_micro_cny), 0) AS total
            FROM credit_ledger
            WHERE user_id = ? AND delta_micro_cny > 0 AND kind IN ('redeem', 'adjust')
            """,
            (user_id,),
        ).fetchone()
        consumed = conn.execute(
            """
            SELECT COALESCE(SUM(-delta_micro_cny), 0) AS total
            FROM credit_ledger
            WHERE user_id = ? AND kind = 'consume' AND delta_micro_cny < 0
            """,
            (user_id,),
        ).fetchone()
        grants = available_grants(conn, user_id, ts)
        pending = conn.execute(
            """
            SELECT v.voucher_code, c.name, c.amount_micro_cny
            FROM promo_vouchers v
            JOIN promo_campaigns c ON c.id = v.campaign_id
            WHERE v.claimed_by_user_id = ? AND v.status = 'claimed' AND c.status='active'
              AND (c.starts_at IS NULL OR c.starts_at<=?) AND (c.ends_at IS NULL OR c.ends_at>?)
            ORDER BY v.claimed_at DESC, v.id DESC
            """,
            (user_id, ts, ts),
        ).fetchall()
    return {
        "billing_enabled": enabled,
        "available_micro_cny": available,
        "available_cny": format_cny(available),
        "total_granted_cny": format_cny(int(granted["total"])),
        "total_consumed_cny": format_cny(int(consumed["total"])),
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
                "remaining_cny": format_cny(int(row["available_micro_cny"])),
                "remaining_micro_cny": int(row["available_micro_cny"]),
                "expires_at": int(row["expires_at"]),
                "source": str(row["source"]),
            }
            for row in grants
            if row["available_micro_cny"] > 0
        ],
    }


def upsert_pricing(
    db: DatabasePool,
    *,
    model_ref: str,
    input_micro: int,
    output_micro: int,
    cache_read_micro: int,
    cache_write_micro: int,
    effective_from: int,
    enabled: bool,
    actor_id: int,
) -> dict[str, Any]:
    ts = now_ts()
    with db.transaction() as conn:
        conn.execute(
            """
            INSERT INTO model_pricing(
              model_ref, input_micro_cny_per_1m, output_micro_cny_per_1m,
              cache_read_micro_cny_per_1m, cache_write_micro_cny_per_1m,
              effective_from, enabled, updated_by, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(model_ref, effective_from) DO UPDATE SET
              input_micro_cny_per_1m = excluded.input_micro_cny_per_1m,
              output_micro_cny_per_1m = excluded.output_micro_cny_per_1m,
              cache_read_micro_cny_per_1m = excluded.cache_read_micro_cny_per_1m,
              cache_write_micro_cny_per_1m = excluded.cache_write_micro_cny_per_1m,
              enabled = excluded.enabled,
              updated_by = excluded.updated_by,
              updated_at = excluded.updated_at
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
            ),
        )
    return {"model_ref": model_ref, "effective_from": effective_from}


def list_pricing(db: DatabasePool) -> list[dict[str, Any]]:
    with db.connect() as conn:
        now = now_ts()
        rows = conn.execute(
            "SELECT * FROM model_pricing ORDER BY model_ref, effective_from DESC"
        ).fetchall()
    latest: dict[str, int] = {}
    for row in rows:
        if int(row["effective_from"]) <= now:
            latest.setdefault(str(row["model_ref"]), int(row["id"]))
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
            "active": bool(row["enabled"]) and latest.get(str(row["model_ref"])) == int(row["id"]),
            "effective_from": int(row["effective_from"]),
            "enabled": bool(row["enabled"]),
            "per_call": str(row["model_ref"]).startswith(PLUGIN_PREFIX),
        }
        for row in rows
    ]


def ledger_page(
    db: DatabasePool,
    user_id: int,
    *,
    page: int,
    page_size: int,
    kind: str,
) -> dict[str, Any]:
    where = "user_id = ?"
    params: list[Any] = [user_id]
    if kind != "all":
        where += " AND kind = ?"
        params.append(kind)
    offset = (page - 1) * page_size
    with db.connect() as conn:
        total = int(
            conn.execute(
                f"SELECT COUNT(*) AS n FROM credit_ledger WHERE {where}", params
            ).fetchone()["n"]
        )
        rows = conn.execute(
            f"""
            SELECT * FROM credit_ledger
            WHERE {where}
            ORDER BY created_at DESC, id DESC
            LIMIT ? OFFSET ?
            """,
            (*params, page_size, offset),
        ).fetchall()
    return {
        "page": page,
        "page_size": page_size,
        "total": total,
        "items": [
            {
                "id": int(row["id"]),
                "kind": str(row["kind"]),
                "delta_micro_cny": int(row["delta_micro_cny"]),
                "delta_cny": format_cny(int(row["delta_micro_cny"])),
                "balance_after_cny": format_cny(int(row["balance_after_micro_cny"])),
                "model_ref": row["model_ref"],
                "meta": json.loads(row["meta_json"] or "{}"),
                "created_at": int(row["created_at"]),
            }
            for row in rows
        ],
    }
