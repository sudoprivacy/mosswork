"""Read-only billing operations. Only explicitly selected fields leave the database."""

from __future__ import annotations

import json
from typing import Any

from octop.infra.credits.billing import ledger_page, wallet_summary
from octop.infra.db.pool import DatabasePool
from octop.infra.errors import ErrorCode, MossworkError


def active_card_partners(db: DatabasePool) -> list[dict[str, Any]]:
    with db.connect() as conn:
        return [
            dict(row)
            for row in conn.execute(
                "SELECT id, name, discount_ppm FROM channel_partners "
                "WHERE status='active' ORDER BY id DESC"
            )
        ]


def wallet_profile(
    db: DatabasePool, user_id: int, *, page: int, kind: str, bucket: str | None
) -> dict[str, Any]:
    summary = wallet_summary(db, user_id)
    result: dict[str, Any] = {
        "summary": summary,
        "ledger": ledger_page(db, user_id, page=page, page_size=10, kind=kind, bucket=bucket),
    }
    with db.connect() as conn:
        account = conn.execute(
            """SELECT daily_cap_micro_cny,monthly_cap_micro_cny,
            low_balance_threshold_micro_cny,auto_freeze_on_debt FROM credit_accounts WHERE user_id=?""",
            (user_id,),
        ).fetchone()
        result["limits"] = dict(account) if account else {}
        result["usage"] = [
            dict(r)
            for r in conn.execute(
                """SELECT model_ref,SUM(-delta_micro_cny) AS amount_micro_cny
              FROM credit_ledger WHERE user_id=? AND kind IN ('consume','debt') GROUP BY model_ref ORDER BY amount_micro_cny DESC""",
                (user_id,),
            )
        ]
        result["refunds"] = [
            dict(r)
            for r in conn.execute(
                """SELECT refund_no,amount_micro_cny,status FROM credit_refunds
              WHERE user_id=? ORDER BY id DESC LIMIT 100""",
                (user_id,),
            )
        ]
        result["history"] = [
            dict(r)
            for r in conn.execute(
                """SELECT a.id,a.ts,a.action,COALESCE(u.username,a.actor) AS operator
            FROM audit_log a LEFT JOIN users u ON CAST(u.id AS TEXT)=a.actor
            WHERE (a.target=? AND a.action LIKE ?) OR a.target IN
            (SELECT order_no FROM recharge_orders WHERE user_id=?) OR a.target IN
            (SELECT refund_no FROM credit_refunds WHERE user_id=?)
            ORDER BY a.id DESC LIMIT 100""",
                (str(user_id), "credits.%", user_id, user_id),
            )
        ]
    return result


def order_detail(db: DatabasePool, order_id: int, *, show_receipts: bool) -> dict[str, Any]:
    with db.connect() as conn:
        row = conn.execute(
            """SELECT o.order_no,o.payment_ref,o.payer_name,o.proof_file_ids_json,o.note,o.paid_at,
            o.method,o.channel,o.created_at,o.bonus_micro_cny,o.paid_amount_micro_cny,o.refunded_micro_cny,u.username
            FROM recharge_orders o LEFT JOIN users u ON u.id=o.user_id WHERE o.id=?""",
            (order_id,),
        ).fetchone()
        if row is None:
            raise MossworkError(ErrorCode.NOT_FOUND, "order missing")
        data = dict(row)
        proof = data.pop("proof_file_ids_json")
        if show_receipts:
            data["proof_file_ids"] = json.loads(proof or "[]")
            data["events"] = [
                dict(r)
                for r in conn.execute(
                    """SELECT provider,event_id,result,received_at
                FROM payment_webhook_events WHERE order_no=? ORDER BY received_at DESC LIMIT 100""",
                    (row["order_no"],),
                )
            ]
        else:
            for key in ("payer_name", "note", "payment_ref"):
                data.pop(key, None)
        return data


def payment_events(db: DatabasePool) -> list[dict[str, Any]]:
    with db.connect() as conn:
        return [
            dict(r)
            for r in conn.execute("""SELECT provider,event_id,order_no,result,received_at
            FROM payment_webhook_events ORDER BY received_at DESC LIMIT 200""")
        ]


def model_budgets(db: DatabasePool) -> list[dict[str, Any]]:
    with db.connect() as conn:
        return [
            dict(r)
            for r in conn.execute(
                "SELECT model_ref,daily_micro_cny FROM model_budgets ORDER BY model_ref"
            )
        ]
