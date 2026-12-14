"""Monthly wallet statements, close snapshots and invoice registration."""

from __future__ import annotations

import json
from typing import Any, Literal

from octop.infra.credits.billing import for_update, lock_account
from octop.infra.credits.recharge import shanghai_month_bounds
from octop.infra.db.pool import DatabasePool
from octop.infra.db.repos._base import now_ts
from octop.infra.errors import ErrorCode, MossworkError


def _conflict(reason: str) -> MossworkError:
    return MossworkError(
        ErrorCode.RECHARGE_STATE_INVALID, reason, status=409, details={"reason": reason}
    )


def _statements(conn: Any, month: str, user_id: int | None = None) -> dict[int, dict[str, Any]]:
    start, end = shanghai_month_bounds(month)
    scope = "" if user_id is None else " AND l.user_id=?"
    rows = conn.execute(
        f"""SELECT l.user_id,l.kind,l.bucket,l.model_ref,
                   CASE WHEN l.created_at < ? THEN 1 ELSE 0 END AS opening,
                   SUM(l.delta_micro_cny) AS net, SUM(COALESCE(l.cost_micro_cny,0)) AS cost,
                   SUM(CASE WHEN l.kind='consume' AND l.bucket='paid' THEN
                       -l.delta_micro_cny * CAST(COALESCE(g.cost_basis_ppm,1000000) AS NUMERIC)
                       ELSE 0 END) AS earned_ppm
            FROM credit_ledger l LEFT JOIN credit_grants g ON l.grant_id=g.id
            WHERE l.created_at < ? {scope}
            GROUP BY l.user_id,l.kind,l.bucket,l.model_ref,opening""",
        [start, end, *([user_id] if user_id is not None else [])],
    )
    result: dict[int, dict[str, Any]] = {}
    for row in rows:
        uid = int(row["user_id"])
        item = result.setdefault(uid, _empty(month, uid))
        delta = int(row["net"])
        item["closing_micro_cny"] += delta
        if row["opening"]:
            item["opening_micro_cny"] += delta
            continue
        kind = row["kind"]
        item["movements"][kind] = item["movements"].get(kind, 0) + delta
        if kind == "consume":
            item["revenue_ppm"] += int(row["earned_ppm"])
            item["cost_micro_cny"] += int(row["cost"])
            model = str(row["model_ref"] or "")
            item["models"][model] = item["models"].get(model, 0) - delta
    for item in result.values():
        item["revenue_micro_cny"] = item.pop("revenue_ppm") // 1_000_000
        item["gross_profit_micro_cny"] = item["revenue_micro_cny"] - item["cost_micro_cny"]
    return result


def _empty(month: str, uid: int) -> dict[str, Any]:
    return {
        "month": month,
        "user_id": uid,
        "opening_micro_cny": 0,
        "closing_micro_cny": 0,
        "movements": {},
        "models": {},
        "cost_micro_cny": 0,
        "revenue_ppm": 0,
    }


def month_statement(db: DatabasePool, month: str, user_id: int) -> dict[str, Any]:
    with db.transaction() as conn:
        close = conn.execute(
            "SELECT locked_at FROM billing_month_closes WHERE month=?", (month,)
        ).fetchone()
        if close:
            row = conn.execute(
                "SELECT snapshot_json FROM billing_statements WHERE month=? AND user_id=?",
                (month, user_id),
            ).fetchone()
            item = json.loads(row["snapshot_json"]) if row else {}
        else:
            item = _statements(conn, month, user_id).get(user_id, {})
        return {
            "month": month,
            "user_id": user_id,
            "opening_micro_cny": 0,
            "closing_micro_cny": 0,
            "movements": {},
            "models": {},
            "cost_micro_cny": 0,
            "revenue_micro_cny": 0,
            "gross_profit_micro_cny": 0,
            **item,
            "locked_at": close["locked_at"] if close else None,
        }


def month_report(
    db: DatabasePool, month: str, *, lock_by: int | None = None, now: int | None = None
) -> dict[str, Any]:
    ts = now if now is not None else now_ts()
    start, end = shanghai_month_bounds(month)
    with db.transaction() as conn:
        if db.dialect == "postgresql":
            if lock_by is not None:
                conn.execute("LOCK TABLE billing_month_closes IN SHARE ROW EXCLUSIVE MODE")
            else:
                conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        existing = conn.execute(
            "SELECT totals_json FROM billing_month_closes WHERE month=?", (month,)
        ).fetchone()
        if existing:
            return dict(json.loads(existing["totals_json"]))
        if lock_by is not None and ts < end:
            raise _conflict("billing_period_open")
        rows = _statements(conn, month)
        keys = (
            "opening_micro_cny",
            "closing_micro_cny",
            "revenue_micro_cny",
            "cost_micro_cny",
            "gross_profit_micro_cny",
        )
        result = {k: sum(item[k] for item in rows.values()) for k in keys}
        result.update(
            month=month, accounts=len(rows), locked_at=ts if lock_by is not None else None
        )
        if lock_by is not None:
            conn.execute(
                "INSERT INTO billing_month_closes(month,locked_by,locked_at,totals_json) VALUES(?,?,?,?)",
                (month, lock_by, ts, json.dumps(result)),
            )
            for uid, statement in rows.items():
                conn.execute(
                    "INSERT INTO billing_statements(user_id,month,snapshot_json) VALUES(?,?,?)",
                    (uid, month, json.dumps(statement)),
                )
        return result


def register_invoice(
    db: DatabasePool,
    *,
    user_id: int,
    order_no: str,
    mode: Literal["A", "B"],
    month: str | None,
    amount: int,
    title: str,
    tax_id: str,
) -> dict[str, Any]:
    if amount <= 0:
        raise _conflict("positive_invoice_amount_required")
    with db.transaction() as conn:
        lock_account(conn, user_id, now_ts(), db.dialect)
        order = conn.execute(
            "SELECT * FROM recharge_orders WHERE user_id=? AND order_no=?" + for_update(db.dialect),
            (user_id, order_no),
        ).fetchone()
        if order is None or order["status"] not in {"credited", "partially_refunded", "refunding"}:
            raise _conflict("credited_order_required")
        orders = conn.execute(
            "SELECT mode,month,SUM(amount_micro_cny) AS total FROM credit_invoice_requests WHERE order_id=? AND status<>'rejected' GROUP BY mode,month",
            (order["id"],),
        ).fetchall()
        if any(row["mode"] != mode for row in orders):
            raise _conflict("invoice_mode_conflict")
        if mode == "A":
            month = None
            cap = int(order["paid_amount_micro_cny"]) - int(order["refunded_micro_cny"])
        else:
            if month is None:
                raise _conflict("invoice_month_required")
            start, end = shanghai_month_bounds(month)
            row = conn.execute(
                """SELECT COALESCE(SUM(-l.delta_micro_cny * CAST(g.cost_basis_ppm AS NUMERIC)),0) AS earned
                                FROM credit_ledger l JOIN credit_grants g ON g.id=l.grant_id
                                WHERE g.recharge_order_id=? AND g.bucket='paid' AND l.kind='consume'
                                  AND l.created_at>=? AND l.created_at<?""",
                (order["id"], start, end),
            ).fetchone()
            cap = int(row["earned"]) // 1_000_000
        if amount > cap - sum(int(row["total"]) for row in orders if row["month"] == month):
            raise _conflict("invoice_amount_exceeded")
        row = conn.execute(
            """INSERT INTO credit_invoice_requests
                (order_id,user_id,mode,month,title,tax_id,amount_micro_cny,status,created_at)
                VALUES(?,?,?,?,?,?,?,'requested',?) RETURNING id""",
            (order["id"], user_id, mode, month, title, tax_id, amount, now_ts()),
        ).fetchone()
        return {"id": int(row["id"]), "status": "requested", "mode": mode}


def review_invoice(
    db: DatabasePool, invoice_id: int, *, reviewer: int, status: str, reference: str
) -> dict[str, Any]:
    old = "issued" if status == "mailed" else "requested"
    with db.transaction() as conn:
        changed = conn.execute(
            """UPDATE credit_invoice_requests SET status=?,reference=?,reviewed_by=?,reviewed_at=?
                               WHERE id=? AND status=?""",
            (status, reference, reviewer, now_ts(), invoice_id, old),
        )
        if changed.rowcount != 1:
            raise _conflict("invoice_state_invalid")
    return {"id": invoice_id, "status": status}


def margin_rows(conn: Any, start: int, end: int, group: str) -> list[dict[str, Any]]:
    dimension = {"model": "l.model_ref", "campaign": "l.campaign_id", "day": "l.created_at"}[group]
    if group == "day":
        dimension = "CAST((l.created_at + 28800) / 86400 AS INTEGER)"
    rows = conn.execute(
        f"""SELECT {dimension} AS dimension,SUM(-l.delta_micro_cny) AS sale,
                 SUM(COALESCE(l.cost_micro_cny,0)) AS cost,
                 SUM(CASE WHEN l.bucket='paid' THEN -l.delta_micro_cny * CAST(COALESCE(g.cost_basis_ppm,1000000) AS NUMERIC) ELSE 0 END) AS earned,
                 SUM(CASE WHEN l.bucket<>'paid' THEN -l.delta_micro_cny ELSE 0 END) AS marketing
                 FROM credit_ledger l LEFT JOIN credit_grants g ON g.id=l.grant_id
                 WHERE l.kind='consume' AND l.created_at>=? AND l.created_at<? GROUP BY {dimension} ORDER BY dimension""",
        (start, end),
    )
    results = []
    for row in rows:
        recognized = int(row["earned"]) // 1_000_000
        cost = int(row["cost"])
        marketing = int(row["marketing"])
        dimension_value = row["dimension"]
        if group == "day":
            from datetime import UTC, datetime

            dimension_value = (
                datetime.fromtimestamp(int(dimension_value) * 86400, UTC).date().isoformat()
            )
        results.append(
            {
                "group": dimension_value,
                "sale_micro_cny": int(row["sale"]),
                "revenue_micro_cny": recognized,
                "marketing_micro_cny": marketing,
                "cost_micro_cny": cost,
                "margin_micro_cny": recognized + marketing - cost,
            }
        )
    return results


def export_month(db: DatabasePool, month: str) -> bytes:
    import io

    from openpyxl import Workbook
    from openpyxl.cell import WriteOnlyCell

    start, end = shanghai_month_bounds(month)
    summary = month_report(db, month)
    book = Workbook(write_only=True)
    overview = book.create_sheet("月结总览")
    overview.append(["month", month])
    for key, value in summary.items():
        if key != "month":
            overview.append([key, value])
    queries = [
        (
            "资金分桶",
            """SELECT bucket,SUM(CASE WHEN created_at<? THEN delta_micro_cny ELSE 0 END) AS opening,
                    SUM(CASE WHEN created_at>=? AND delta_micro_cny>0 THEN delta_micro_cny ELSE 0 END) AS additions,
                    SUM(CASE WHEN created_at>=? AND delta_micro_cny<0 THEN -delta_micro_cny ELSE 0 END) AS deductions,
                    SUM(delta_micro_cny) AS closing FROM credit_ledger WHERE created_at<? GROUP BY bucket""",
            (start, start, start, end),
            ["bucket", "opening", "additions", "deductions", "closing"],
        ),
        (
            "充值单",
            "SELECT order_no,user_id,channel,paid_amount_micro_cny,paid_at FROM recharge_orders WHERE paid_at>=? AND paid_at<? ORDER BY id",
            (start, end),
            ["order_no", "user_id", "channel", "paid_amount_micro_cny", "paid_at"],
        ),
        (
            "退款",
            "SELECT refund_no,user_id,amount_micro_cny,paid_at FROM credit_refunds WHERE paid_at>=? AND paid_at<? ORDER BY id",
            (start, end),
            ["refund_no", "user_id", "amount_micro_cny", "paid_at"],
        ),
        (
            "欠款与核销",
            "SELECT user_id,kind,delta_micro_cny,created_at FROM credit_ledger WHERE kind IN ('debt','debt_repay','writeoff') AND created_at>=? AND created_at<? ORDER BY id",
            (start, end),
            ["user_id", "kind", "delta_micro_cny", "created_at"],
        ),
        (
            "未结算用量",
            "SELECT id,user_id,model_ref,amount_micro_cny,status FROM credit_holds WHERE status='settlement_failed' AND created_at>=? AND created_at<? ORDER BY id",
            (start, end),
            ["id", "user_id", "model_ref", "amount_micro_cny", "status"],
        ),
        (
            "原始流水",
            "SELECT id,user_id,bucket,kind,delta_micro_cny,created_at FROM credit_ledger WHERE created_at>=? AND created_at<? ORDER BY id",
            (start, end),
            ["id", "user_id", "bucket", "kind", "delta_micro_cny", "created_at"],
        ),
    ]
    with db.transaction() as conn:
        if db.dialect == "postgresql":
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        margin = book.create_sheet("模型毛利")
        columns = [
            "group",
            "sale_micro_cny",
            "revenue_micro_cny",
            "marketing_micro_cny",
            "cost_micro_cny",
            "margin_micro_cny",
        ]
        margin.append(columns)
        for row in margin_rows(conn, start, end, "model"):
            model = WriteOnlyCell(margin, value=row["group"])
            model.data_type = "s"
            margin.append([model, *[row[k] for k in columns[1:]]])
        for title, query, params, columns in queries:
            sheet = book.create_sheet(title)
            sheet.append(columns)
            for row in conn.execute(query, params):
                values = []
                for key in columns:
                    value = row[key]
                    if isinstance(value, str):
                        cell = WriteOnlyCell(sheet, value=value)
                        cell.data_type = "s"
                        value = cell
                    values.append(value)
                sheet.append(values)
    output = io.BytesIO()
    book.save(output)
    return output.getvalue()
