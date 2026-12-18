"""Billing operations shared by the scheduler and operator console."""

from __future__ import annotations

import csv
import io
import json
from decimal import DecimalException
from typing import Any

from octop.infra.credits.billing import cny_to_micro, for_update
from octop.infra.credits.holds import period_start
from octop.infra.credits.recharge import RechargeService, order_no
from octop.infra.db.pool import DatabasePool
from octop.infra.db.repos._base import now_ts
from octop.infra.db.repos.credit_usage import is_event_account
from octop.infra.errors import ErrorCode, MossworkError
from octop.infra.identity.phone_auth import normalize_phone


def expire_reviews(conn: Any, now: int) -> None:
    conn.execute(
        """UPDATE credit_approval_requests SET status='rejected',resolved_at=?
                    WHERE status='pending' AND created_at<=?""",
        (now, now - 72 * 3600),
    )


def import_recharges(
    db: DatabasePool, text: str, batch_no: str, actor: int, *, dry_run: bool
) -> dict[str, Any]:
    rows = list(csv.DictReader(io.StringIO(text.lstrip("\ufeff"))))
    if not 1 <= len(rows) <= 5000:
        raise MossworkError(
            ErrorCode.RECHARGE_STATE_INVALID, "batch must contain 1–5000 rows", status=422,
            details={"billing_issue": "batch_size"},
        )
    results = []
    ts = now_ts()
    with db.transaction() as conn:
        previous = conn.execute(
            "SELECT * FROM billing_imports WHERE batch_no=?" + for_update(db.dialect), (batch_no,)
        ).fetchone()
        if previous:
            if previous["source_csv"] != text or previous["created_by"] != actor:
                raise MossworkError(
                    ErrorCode.IDEMPOTENCY_CONFLICT, "batch number reused", status=409
                )
            return dict(json.loads(previous["result_json"]))
        seen = set()
        entries = []
        for i, row in enumerate(rows, 2):
            ref = (row.get("payment_ref") or "").strip()
            try:
                uid = int(row.get("user_id") or 0)
                user = conn.execute(
                    "SELECT id, role, promo_registered FROM users WHERE id=? OR phone=?",
                    (uid, normalize_phone(row.get("phone")) if not uid else None),
                ).fetchone()
                principal = cny_to_micro(row.get("principal_cny") or "")
                bonus = cny_to_micro(row.get("bonus_cny") or "0")
                days = int(row.get("bonus_valid_days") or 365)
                if (
                    not user
                    or not is_event_account(user["role"], bool(user["promo_registered"]))
                    or not ref
                    or principal <= 0
                    or bonus < 0
                    or days <= 0
                    or max(principal, bonus) > 2**63 - 1
                ):
                    raise ValueError("invalid_fields")
                if (
                    ref in seen
                    or conn.execute(
                        "SELECT 1 FROM recharge_orders WHERE payment_ref=?", (ref,)
                    ).fetchone()
                ):
                    raise ValueError("duplicate_reference")
                seen.add(ref)
                entries.append((user["id"], principal, bonus, days, ref, row.get("note") or ""))
                results.append({"line": i, "payment_ref": ref, "valid": True})
            except (DecimalException, TypeError, ValueError, OverflowError):
                results.append({"line": i, "payment_ref": ref, "valid": False})
        result = {
            "batch_no": batch_no,
            "rows": results,
            "valid": len(rows) == len(entries),
            "submitted": False,
        }
        if dry_run or not result["valid"]:
            return result
        batch = conn.execute(
            "INSERT INTO billing_imports(batch_no,source_csv,result_json,created_by) VALUES(?,?,?,?) RETURNING id",
            (batch_no, text, "{}", actor),
        ).fetchone()["id"]
        for uid, principal, bonus, days, ref, note in entries:
            conn.execute(
                """INSERT INTO recharge_orders(order_no,user_id,channel,method,currency,paid_amount_micro_cny,principal_micro_cny,
                        bonus_micro_cny,bonus_valid_days,status,payment_ref,idempotency_key,note,created_by,created_at,updated_at,import_id)
                        VALUES(?,?,'corporate_batch','bank_transfer','CNY',?,?,?,?,'pending',?,?,?,?,?,?,?)""",
                (
                    order_no(ts),
                    uid,
                    principal,
                    principal,
                    bonus,
                    days,
                    ref,
                    f"batch/{batch}/{ref}",
                    note,
                    actor,
                    ts,
                    ts,
                    batch,
                ),
            )
        review = conn.execute(
            """INSERT INTO credit_approval_requests(kind,target_type,target_id,status,requested_by,created_at)
                          VALUES('batch_recharge','billing_import',?,'pending',?,?) RETURNING id""",
            (batch, actor, ts),
        ).fetchone()["id"]
        result.update(submitted=True, approval_id=review)
        conn.execute(
            "UPDATE billing_imports SET result_json=? WHERE id=?", (json.dumps(result), batch)
        )
        return result


def approve_batch(db: DatabasePool, review_id: int, reviewer: int) -> dict[str, Any]:
    ts = now_ts()
    with db.transaction() as conn:
        row = conn.execute(
            "SELECT * FROM credit_approval_requests WHERE id=?" + for_update(db.dialect),
            (review_id,),
        ).fetchone()
        if row["requested_by"] == reviewer or row["created_at"] <= ts - 72 * 3600:
            raise MossworkError(ErrorCode.FORBIDDEN, "review unavailable", status=403)
        if row["status"] != "pending":
            return {"id": review_id, "status": row["status"]}
        service = RechargeService(db)
        for order in conn.execute(
            "SELECT id FROM recharge_orders WHERE import_id=? ORDER BY user_id,id",
            (row["target_id"],),
        ).fetchall():
            conn.execute(
                "UPDATE recharge_orders SET status='paid',paid_at=?,paid_confirmed_by=? WHERE id=? AND status='pending'",
                (ts, reviewer, order["id"]),
            )
            service.credit(int(order["id"]), actor=str(reviewer), now=ts, conn=conn)
        conn.execute(
            "UPDATE credit_approval_requests SET status='approved',resolved_at=?,resolved_by=? WHERE id=?",
            (ts, reviewer, review_id),
        )
        return {"id": review_id, "status": "approved"}


def scan_alerts(db: DatabasePool, *, now: int | None = None) -> None:
    ts = now if now is not None else now_ts()
    with db.transaction() as conn:
        expire_reviews(conn, ts)
        from octop.infra.credits.finance import margin_rows

        day = period_start(ts)
        for item in margin_rows(conn, day, ts + 1, "model"):
            model = item["group"]
            if not model:
                continue
            ratio = item.get("margin_ppm")
            hit = item.get("cache_hit_ppm")
            kinds = []
            if item.get("missing_cost_count"):
                kinds.append("missing_cost")
            if ratio is not None and ratio < 150000:
                kinds.append("low_margin")
            if hit is not None:
                old = conn.execute(
                    """SELECT SUM(cache_read_tokens),SUM(input_tokens) FROM usage_log
                    WHERE model=? AND ts>=? AND ts<?""",
                    (model, day - 7 * 86400, day),
                ).fetchone()
                if old[1] and hit * int(old[1]) < 700000 * int(old[0] or 0):
                    kinds.append("cache_drop")
            for kind in kinds:
                conn.execute(
                    """INSERT INTO billing_alerts(event_key,kind,model_ref,amount_micro_cny,created_at)
                    VALUES(?,?,?,?,?) ON CONFLICT(event_key) DO NOTHING""",
                    (f"{kind}/{model}/{day}", kind, model, item["cost_micro_cny"], ts),
                )
        for row in conn.execute(
            """SELECT r.user_id,r.freeze_on_spike,SUM(-l.delta_micro_cny) AS amount
                  FROM billing_alert_rules r JOIN credit_ledger l ON r.user_id=l.user_id
                  WHERE l.kind='consume' AND l.created_at>? GROUP BY r.user_id,r.hourly_micro_cny,r.freeze_on_spike
                  HAVING SUM(-l.delta_micro_cny)>=r.hourly_micro_cny
                    AND SUM(-l.delta_micro_cny)*168 > 3*(SELECT COALESCE(SUM(-h.delta_micro_cny),0)
                     FROM credit_ledger h WHERE h.kind='consume' AND h.user_id=r.user_id AND h.created_at>=? AND h.created_at<=?)""",
            (ts - 3600, ts - 169 * 3600, ts - 3600),
        ).fetchall():
            uid = int(row["user_id"])
            inserted = conn.execute(
                """INSERT INTO billing_alerts(event_key,user_id,kind,amount_micro_cny,created_at)
                      VALUES(?,?,'spike',?,?) ON CONFLICT(event_key) DO NOTHING""",
                (f"spike/{uid}/{ts // 3600}", uid, row["amount"], ts),
            )
            if row["freeze_on_spike"] and inserted.rowcount:
                conn.execute(
                    "UPDATE credit_accounts SET status='frozen',frozen_reason='spike',frozen_at=? WHERE user_id=? AND status='active'",
                    (ts, uid),
                )
        rows = conn.execute(
            """SELECT a.user_id,a.low_balance_threshold_micro_cny,a.debt_micro_cny,
          COALESCE(SUM(g.remaining_micro_cny),0)-a.reserved_micro_cny-a.debt_micro_cny AS available
          FROM credit_accounts a LEFT JOIN credit_grants g ON g.user_id=a.user_id AND g.expired_at IS NULL AND g.expires_at>?
          GROUP BY a.user_id,a.low_balance_threshold_micro_cny,a.debt_micro_cny,a.reserved_micro_cny""",
            (ts,),
        ).fetchall()
        for row in rows:
            uid = int(row["user_id"])
            for kind, value, notify in (
                (
                    "low_balance",
                    row["available"],
                    row["available"]
                    < (
                        row["low_balance_threshold_micro_cny"]
                        if row["low_balance_threshold_micro_cny"] is not None
                        else 10_000_000
                    ),
                ),
                ("debt", row["debt_micro_cny"], row["debt_micro_cny"] > 0),
            ):
                if notify:
                    _notify(conn, uid, kind, kind, int(value), ts)
        for row in conn.execute(
            """SELECT id,user_id,remaining_micro_cny,expires_at FROM credit_grants
          WHERE bucket<>'paid' AND expired_at IS NULL AND remaining_micro_cny>0 AND expires_at>? AND expires_at<=?""",
            (ts, ts + 7 * 86400),
        ):
            days = 1 if row["expires_at"] <= ts + 86400 else 7
            _notify(
                conn,
                row["user_id"],
                "expiry",
                f"expiry/{row['id']}/{days}",
                row["remaining_micro_cny"],
                ts,
            )


def _notify(conn: Any, uid: int, kind: str, key: str, value: int, ts: int) -> None:
    old = conn.execute(
        "SELECT created_at FROM credit_notifications WHERE user_id=? AND kind=? ORDER BY created_at DESC LIMIT 1",
        (uid, kind),
    ).fetchone()
    if old and kind != "expiry" and ts - int(old["created_at"]) < 86400:
        return
    event = key if kind == "expiry" else f"{key}/{ts // 86400}"
    conn.execute(
        """INSERT INTO credit_notifications(user_id,event_key,kind,amount_micro_cny,created_at)
                    VALUES(?,?,?,?,?) ON CONFLICT(user_id,event_key) DO NOTHING""",
        (uid, event, kind, value, ts),
    )


def check_model_budget(conn: Any, dialect: str, ref: str, now: int, amount: int | None) -> None:
    budget = conn.execute(
        "SELECT daily_micro_cny FROM model_budgets WHERE model_ref=?" + for_update(dialect), (ref,)
    ).fetchone()
    if not budget:
        return
    if amount is None:
        raise MossworkError(ErrorCode.MODEL_PRICING_MISSING, "model budget requires upstream costs")
    reserved = conn.execute(
        """SELECT COALESCE(SUM(COALESCE(estimated_cost_micro_cny,amount_micro_cny)),0) FROM credit_holds WHERE model_ref=?
               AND status IN ('held','settlement_failed')""",
        (ref,),
    ).fetchone()[0]
    if ref.startswith("plugin:"):
        reserved += conn.execute(
            """SELECT COALESCE(SUM(COALESCE(estimated_cost_micro_cny,amount_micro_cny)),0)
               FROM credit_plugin_operations WHERE plugin=? AND status='reserved'""",
            (ref[7:],),
        ).fetchone()[0]
    spent = conn.execute(
        "SELECT COALESCE(SUM(cost_micro_cny),0) FROM credit_ledger WHERE model_ref=? AND kind='consume' AND created_at>=?",
        (ref, period_start(now)),
    ).fetchone()[0]
    if int(spent) + int(reserved) + amount > int(budget["daily_micro_cny"]):
        raise MossworkError(
            ErrorCode.CREDIT_DAILY_CAP_REACHED,
            "daily model budget reached",
            status=429,
            details={"model": ref},
        )


def request_wallet_review(
    db: DatabasePool, *, kind: str, user_id: int, actor_id: int, payload: dict[str, Any]
) -> int | None:
    from octop.infra.credits.policy import approval_threshold_micro, writeoff_threshold_micro

    amount = abs(int(payload["amount_micro"] if kind == "writeoff" else payload["delta_micro"]))
    with db.transaction() as conn:
        threshold = (
            writeoff_threshold_micro(conn) if kind == "writeoff" else approval_threshold_micro(conn)
        )
        if amount < threshold:
            return None
        if not conn.execute(
            "SELECT id FROM users WHERE id=?" + for_update(db.dialect), (user_id,)
        ).fetchone():
            raise MossworkError(ErrorCode.NOT_FOUND, "wallet owner not found")
        saved = json.dumps(payload, sort_keys=True)
        prior = conn.execute(
            "SELECT id FROM credit_approval_requests WHERE kind=? AND target_id=? AND requested_by=? AND payload_json=? AND status='pending' AND created_at>? ORDER BY id DESC LIMIT 1",
            (kind, user_id, actor_id, saved, now_ts() - 72 * 3600),
        ).fetchone()
        if prior:
            return int(prior["id"])
        row = conn.execute(
            """INSERT INTO credit_approval_requests(kind,target_type,target_id,status,requested_by,payload_json,created_at)
                            VALUES(?,'wallet',?,'pending',?,?,?) RETURNING id""",
            (kind, user_id, actor_id, saved, now_ts()),
        ).fetchone()
        return int(row["id"])


def approve_wallet_review(db: DatabasePool, review_id: int, actor_id: int) -> dict[str, Any]:
    from octop.infra.credits.billing import manual_adjust

    with db.transaction() as conn:
        row = conn.execute(
            "SELECT * FROM credit_approval_requests WHERE id=?" + for_update(db.dialect),
            (review_id,),
        ).fetchone()
        ts = now_ts()
        if row["requested_by"] == actor_id or row["created_at"] <= ts - 72 * 3600:
            raise MossworkError(ErrorCode.FORBIDDEN, "review unavailable", status=403)
        if row["status"] != "pending":
            return {"id": review_id, "status": row["status"]}
        payload = json.loads(row["payload_json"])
        if row["kind"] == "wallet_adjust":
            manual_adjust(db, user_id=int(row["target_id"]), **payload, transaction=conn)
        else:
            RechargeService(db).writeoff(
                int(row["target_id"]), **payload, actor_id=actor_id, review_transaction=conn
            )
        conn.execute(
            "UPDATE credit_approval_requests SET status='approved',resolved_at=?,resolved_by=? WHERE id=?",
            (ts, actor_id, review_id),
        )
        return {"id": review_id, "status": "approved"}
