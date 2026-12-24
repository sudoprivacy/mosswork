"""Read-only billing operations. Only explicitly selected fields leave the database."""

from __future__ import annotations

import json
from typing import Any

from octop.infra.credits.billing import format_cny, ledger_page, wallet_summary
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


def page_rows(
    db: DatabasePool,
    sql: str,
    params: tuple[Any, ...],
    page: int,
    order_by: str,
    page_size: int = 10,
) -> dict[str, Any]:
    """Only the data query needs the server-defined sort order."""
    offset = (page - 1) * page_size
    with db.connect() as conn:
        rows = list(
            conn.execute(
                f"{sql} ORDER BY {order_by} LIMIT ? OFFSET ?", (*params, page_size + 1, offset)
            )
        )
        if len(rows) <= page_size and (rows or not offset):
            total = offset + len(rows)
        else:
            total = conn.execute(f"SELECT COUNT(*) FROM ({sql}) AS matches", params).fetchone()[0]
        return {
            "items": [dict(row) for row in rows[:page_size]],
            "total": int(total),
            "page": page,
            "page_size": page_size,
        }


def card_page(db: DatabasePool, q: str, page: int | None) -> dict[str, Any]:
    sql = """SELECT c.card_no,c.redeem_deadline,c.status,c.batch_id,c.redeemed_by_user_id,
        u.username AS redeemed_by_username FROM prepaid_cards c
        LEFT JOIN users u ON u.id=c.redeemed_by_user_id"""
    params: tuple[Any, ...] = ()
    if q:
        numeric = (
            int(q)
            if q.isascii() and q.isdigit() and len(q) < 19 and not q.startswith("0")
            else None
        )
        sql += """
            WHERE c.card_no=? OR c.batch_id=? OR c.redeemed_by_user_id=?
            OR c.redeemed_by_user_id IN (SELECT id FROM users WHERE LOWER(username)=LOWER(?))"""
        params = (q, numeric, numeric, q)
    return page_rows(db, sql, params, page or 1, "c.id DESC", 20 if page else 50)


def unsettled_page(db: DatabasePool, page: int | None) -> dict[str, Any]:
    data = page_rows(
        db,
        """SELECT h.id,h.user_id,u.username,h.model_ref,h.amount_micro_cny,h.status,
            h.retry_count,h.last_error,h.usage_log_id
            FROM credit_holds h LEFT JOIN users u ON u.id=h.user_id
            WHERE h.status='settlement_failed'""",
        (),
        page or 1,
        "h.created_at,h.id",
        20 if page else 200,
    )
    for row in data["items"]:
        row["amount_cny"] = format_cny(int(row.pop("amount_micro_cny")))
    return data


def wallet_section(
    db: DatabasePool, user_id: int, section: str, page: int | None, month: str | None = None
) -> dict[str, Any]:
    params: tuple[Any, ...] = (user_id,)
    if section == "grants":
        sql = """SELECT id,remaining_micro_cny,bucket,expires_at,source FROM credit_grants
            WHERE user_id=? AND expired_at IS NULL AND remaining_micro_cny>0"""
        order_by = "expires_at,id"
    elif section == "usage":
        window = ""
        if month:
            from octop.infra.credits.recharge import shanghai_month_bounds

            window = " AND created_at>=? AND created_at<?"
            params = (user_id, *shanghai_month_bounds(month))
        sql = f"""SELECT model_ref,SUM(-delta_micro_cny) AS amount_micro_cny
            FROM credit_ledger WHERE user_id=? AND kind IN ('consume','debt') {window}
            GROUP BY model_ref"""
        order_by = "amount_micro_cny DESC,model_ref"
    elif section == "refunds":
        sql = """SELECT refund_no,amount_micro_cny,status FROM credit_refunds
            WHERE user_id=?"""
        order_by = "id DESC"
    elif section == "history":
        sql = """SELECT a.id,a.ts,a.action,COALESCE(u.username,a.actor) AS operator
            FROM audit_log a LEFT JOIN users u ON CAST(u.id AS TEXT)=a.actor
            WHERE (a.target=? AND a.action LIKE ?) OR a.target IN
            (SELECT order_no FROM recharge_orders WHERE user_id=?) OR a.target IN
            (SELECT refund_no FROM credit_refunds WHERE user_id=?)"""
        order_by = "a.id DESC"
        params = (str(user_id), "credits.%", user_id, user_id)
    elif section == "limits":
        with db.connect() as conn:
            account = conn.execute(
                """SELECT daily_cap_micro_cny,monthly_cap_micro_cny,
                low_balance_threshold_micro_cny,auto_freeze_on_debt FROM credit_accounts WHERE user_id=?""",
                params,
            ).fetchone()
            return {"limits": dict(account) if account else {}}
    else:
        raise ValueError("Unknown wallet section")
    if page is None:
        # Older dashboards paginate these arrays locally.
        limit = "" if section == "usage" else " LIMIT 100"
        with db.connect() as conn:
            rows = conn.execute(f"{sql} ORDER BY {order_by}{limit}", params)
            return {"items": [dict(row) for row in rows]}
    return page_rows(db, sql, params, page, order_by)


def wallet_profile(
    db: DatabasePool,
    user_id: int,
    *,
    page: int,
    kind: str,
    bucket: str | None,
    overview: bool = False,
) -> dict[str, Any]:
    result = {
        "summary": wallet_summary(db, user_id, view="balance" if overview else "full"),
        "ledger": ledger_page(db, user_id, page=page, page_size=10, kind=kind, bucket=bucket),
    }
    if not overview:
        result.update(wallet_section(db, user_id, "limits", 1))
        for name in ("usage", "refunds", "history"):
            result[name] = wallet_section(db, user_id, name, None)["items"]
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


_LISTS = {
    "payment_events": (
        "SELECT provider,event_id,order_no,result,received_at FROM payment_webhook_events",
        "received_at DESC,id DESC",
        200,
    ),
    "budgets": ("SELECT model_ref,daily_micro_cny FROM model_budgets", "model_ref", None),
    "invoices": (
        "SELECT i.*,u.username FROM credit_invoice_requests i LEFT JOIN users u ON u.id=i.user_id",
        "i.id DESC",
        200,
    ),
    "list_rules": (
        "SELECT r.*,u.username FROM billing_alert_rules r LEFT JOIN users u ON u.id=r.user_id",
        "r.user_id",
        None,
    ),
    "list_alerts": (
        "SELECT a.*,u.username FROM billing_alerts a LEFT JOIN users u ON u.id=a.user_id",
        "a.id DESC",
        200,
    ),
    "partners": ("SELECT * FROM channel_partners", "id DESC", None),
}


def finance_list(db: DatabasePool, name: str, page: int | None) -> dict[str, Any]:
    sql, order_by, limit = _LISTS[name]
    if page is not None:
        return page_rows(db, sql, (), page, order_by)
    with db.connect() as conn:
        query = f"{sql} ORDER BY {order_by}" + (f" LIMIT {limit}" if limit else "")
        return {"items": [dict(row) for row in conn.execute(query)]}
