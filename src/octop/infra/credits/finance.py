"""Monthly wallet statements, close snapshots and invoice registration."""

from __future__ import annotations

import base64
import json
from typing import Any, Literal

from octop.infra.credits.billing import for_update, format_cny, lock_account
from octop.infra.credits.recharge import shanghai_month_bounds
from octop.infra.db.pool import DatabasePool
from octop.infra.db.repos._base import now_ts
from octop.infra.errors import ErrorCode, MossworkError


def _conflict(reason: str, **details: object) -> MossworkError:
    return MossworkError(
        ErrorCode.RECHARGE_STATE_INVALID,
        reason,
        status=409,
        details={"reason": reason, "billing_issue": reason, **details},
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
            if row["bucket"] == "paid":
                item["paid_consumption_micro_cny"] -= delta
            else:
                item["marketing_micro_cny"] -= delta
            item["revenue_ppm"] += int(row["earned_ppm"])
            item["cost_micro_cny"] += int(row["cost"])
            model = str(row["model_ref"] or "")
            item["models"][model] = item["models"].get(model, 0) - delta
    for shadow in conn.execute(
        f"""SELECT l.user_id,SUM(l.cost_micro_cny) AS cost,
        SUM(CASE WHEN l.cost_micro_cny IS NULL THEN 1 ELSE 0 END) AS missing
        FROM usage_log l WHERE l.billing_status='shadow' AND l.ts>=? AND l.ts<? {scope} GROUP BY l.user_id""",
        [start, end, *([user_id] if user_id is not None else [])],
    ):
        uid = int(shadow["user_id"])
        item = result.setdefault(uid, _empty(month, uid))
        item["shadow_cost_micro_cny"] = int(shadow["cost"] or 0)
        item["cost_micro_cny"] += item["shadow_cost_micro_cny"]
        item["missing_cost_count"] += int(shadow["missing"])
    # A charge can span several grants. Only its last debit carries the cost.
    operation_key = (
        "l.meta_json::json->>'operation_key'"
        if getattr(conn, "dialect", "sqlite") == "postgresql"
        else "json_extract(l.meta_json, '$.operation_key')"
    )
    for missing in conn.execute(
        f"""SELECT user_id, COUNT(*) AS n FROM (
            SELECT l.user_id FROM credit_ledger l
            WHERE l.kind='consume' AND l.created_at>=? AND l.created_at<? {scope}
            GROUP BY l.user_id, l.hold_id, l.usage_log_id,
                CASE WHEN l.hold_id IS NULL AND l.usage_log_id IS NULL THEN
                    COALESCE('op:' || ({operation_key}), CAST(l.id AS TEXT)) END
            HAVING COUNT(l.cost_micro_cny)=0
        ) AS unpriced GROUP BY user_id""",
        [start, end, *([user_id] if user_id is not None else [])],
    ):
        result[int(missing["user_id"])]["missing_cost_count"] += int(missing["n"])
    for item in result.values():
        item["revenue_micro_cny"] = item.pop("revenue_ppm") // 1_000_000
        item["sales_discount_micro_cny"] = (
            item["paid_consumption_micro_cny"] - item["revenue_micro_cny"]
        )
        item["gross_profit_micro_cny"] = (
            item["revenue_micro_cny"] + item["marketing_micro_cny"] - item["cost_micro_cny"]
        )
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
        "marketing_micro_cny": 0,
        "paid_consumption_micro_cny": 0,
        "shadow_cost_micro_cny": 0,
        "missing_cost_count": 0,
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
            "marketing_micro_cny",
            "sales_discount_micro_cny",
            "shadow_cost_micro_cny",
            "missing_cost_count",
        )
        result = {k: sum(item[k] for item in rows.values()) for k in keys}
        result["cash_in_micro_cny"] = int(
            conn.execute(
                """SELECT COALESCE(SUM(paid_amount_micro_cny),0)
            FROM recharge_orders WHERE paid_at>=? AND paid_at<? AND channel<>'card'""",
                (start, end),
            ).fetchone()[0]
        )
        for key, condition in (
            ("principal_liability", "bucket='paid'"),
            ("gift_liability", "bucket IN ('promo','bonus','comp')"),
        ):
            result[key + "_micro_cny"] = int(
                conn.execute(
                    f"SELECT COALESCE(SUM(delta_micro_cny),0) FROM credit_ledger WHERE created_at<? AND {condition}",
                    (end,),
                ).fetchone()[0]
            )
        # A later month can contain the restoration of an earlier refund debit.
        result["refund_micro_cny"] = -sum(
            item["movements"].get("refund", 0) for item in rows.values()
        )
        for key in ("expire", "debt", "debt_repay", "writeoff"):
            result[key + "_micro_cny"] = abs(
                sum(item["movements"].get(key, 0) for item in rows.values())
            )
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
            workbook = _month_workbook(conn, month, result)
            conn.execute(
                "UPDATE billing_month_closes SET export_snapshot=? WHERE month=?",
                (base64.b64encode(workbook).decode("ascii"), month),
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
            (user_id, order_no.strip().upper()),
        ).fetchone()
        if order is None:
            raise _conflict("invoice_order_missing")
        if order["status"] == "refunded":
            reversal = conn.execute(
                """SELECT 1 FROM credit_refunds WHERE order_id=? AND payout_method='reversal'
                   AND status IN ('approved','paid') LIMIT 1""",
                (order["id"],),
            ).fetchone()
            raise _conflict("invoice_order_reversed" if reversal else "invoice_order_refunded")
        if order["status"] not in {"credited", "partially_refunded", "refunding"}:
            raise _conflict(
                {
                    "closed": "invoice_order_closed",
                    "voided": "invoice_order_voided",
                    "pending": "invoice_order_pending",
                }.get(order["status"], "credited_order_required")
            )
        if order["channel"] == "card":
            raise _conflict("invoice_at_card_sale_only")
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
        available = max(0, cap - sum(int(row["total"]) for row in orders if row["month"] == month))
        if amount > available:
            if mode == "B" and cap == 0:
                raise _conflict("invoice_no_consumption")
            if not available:
                raise _conflict("invoice_quota_used" if orders else "invoice_no_balance")
            raise _conflict("invoice_amount_exceeded", available_cny=format_cny(available))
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
    if group in ("model", "day"):
        column = "model" if group == "model" else "CAST((ts+28800) / 86400 AS INTEGER)"
        by_key = {item["group"]: item for item in results}
        for usage in conn.execute(
            f"""SELECT {column} AS dimension,SUM(input_tokens) AS inputs,
            SUM(cache_read_tokens) AS hits,SUM(CASE WHEN billing_status='shadow' THEN cost_micro_cny ELSE 0 END) AS shadow,
            SUM(CASE WHEN billing_status IN ('settled','shadow') AND cost_micro_cny IS NULL THEN 1 ELSE 0 END) AS missing
            FROM usage_log WHERE ts>=? AND ts<? GROUP BY {column}""",
            (start, end),
        ):
            key = usage["dimension"]
            if group == "day":
                from datetime import UTC, datetime

                key = datetime.fromtimestamp(int(key) * 86400, UTC).date().isoformat()
            if key not in by_key:
                by_key[key] = {
                    "group": key,
                    "sale_micro_cny": 0,
                    "revenue_micro_cny": 0,
                    "marketing_micro_cny": 0,
                    "cost_micro_cny": 0,
                    "margin_micro_cny": 0,
                }
                results.append(by_key[key])
            target = by_key[key]
            target["shadow_cost_micro_cny"] = int(usage["shadow"] or 0)
            target["cost_micro_cny"] += target["shadow_cost_micro_cny"]
            target["margin_micro_cny"] -= target["shadow_cost_micro_cny"]
            target["missing_cost_count"] = int(usage["missing"] or 0)
            target["cache_hit_ppm"] = (
                int(usage["hits"] or 0) * 1000000 // int(usage["inputs"])
                if usage["inputs"]
                else None
            )
    for item in results:
        base = item["revenue_micro_cny"] + item["marketing_micro_cny"]
        item["margin_ppm"] = (
            item["margin_micro_cny"] * 1000000 // base
            if base and not item.get("missing_cost_count")
            else None
        )
    return results


def export_month(db: DatabasePool, month: str) -> bytes:
    summary = month_report(db, month)
    with db.transaction() as conn:
        if db.dialect == "postgresql":
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        snapshot = conn.execute(
            "SELECT export_snapshot FROM billing_month_closes WHERE month=?", (month,)
        ).fetchone()
        if snapshot and snapshot["export_snapshot"]:
            return base64.b64decode(snapshot["export_snapshot"])
        return _month_workbook(conn, month, summary)


def _month_workbook(conn: Any, month: str, summary: dict[str, Any]) -> bytes:
    import io

    from openpyxl import Workbook
    from openpyxl.cell import WriteOnlyCell

    start, end = shanghai_month_bounds(month)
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


def record_collection(
    db: DatabasePool, batch_id: int, amount: int, reference: str, actor: int
) -> dict[str, int]:
    ts = now_ts()
    with db.transaction() as conn:
        if db.dialect == "postgresql":
            conn.execute(
                "SELECT pg_advisory_xact_lock(hashtext(?))", ("card-receipt/" + reference,)
            )
        batch = conn.execute(
            "SELECT * FROM prepaid_card_batches WHERE id=?" + for_update(db.dialect), (batch_id,)
        ).fetchone()
        if not batch:
            raise MossworkError(ErrorCode.NOT_FOUND, "card batch missing")
        previous = conn.execute(
            "SELECT payload FROM audit_log WHERE action='credits.cards.collection' AND target=?",
            (reference,),
        ).fetchone()
        if previous:
            saved = json.loads(previous["payload"])
            if saved["batch_id"] == batch_id and saved["amount"] == amount:
                return {"received": amount}
            raise MossworkError(ErrorCode.PAYMENT_REF_DUPLICATE, "duplicate payment", status=409)
        stocks = conn.execute(
            "SELECT * FROM prepaid_card_stock_outs WHERE batch_id=? ORDER BY id"
            + for_update(db.dialect),
            (batch_id,),
        ).fetchall()
        pending = amount
        for stock in stocks:
            applied = min(
                pending,
                max(
                    0,
                    stock["quantity"] * batch["sale_price_micro_cny"]
                    - stock["amount_received_micro_cny"],
                ),
            )
            if applied > 0:
                conn.execute(
                    "UPDATE prepaid_card_stock_outs SET amount_received_micro_cny=amount_received_micro_cny+? WHERE id=?",
                    (applied, stock["id"]),
                )
                pending -= applied
        if amount <= 0 or pending:
            raise MossworkError(
                ErrorCode.CARD_STATE_INVALID,
                "invalid outstanding amount",
                status=409,
                details={"billing_issue": "collection_amount_invalid"},
            )
        due = (
            sum(
                s["quantity"] * batch["sale_price_micro_cny"] - s["amount_received_micro_cny"]
                for s in stocks
            )
            - amount
        )
        conn.execute(
            "UPDATE prepaid_card_batches SET payment_status=?,updated_at=? WHERE id=?",
            ("paid" if due == 0 else "partially_paid", ts, batch_id),
        )
        conn.execute(
            "INSERT INTO audit_log(ts,actor,action,target,payload) VALUES(?,?,'credits.cards.collection',?,?)",
            (ts, str(actor), reference, json.dumps({"batch_id": batch_id, "amount": amount})),
        )
        return {"received": amount}


def register_red_invoice(
    db: DatabasePool, refund_id: int, reference: str, actor: int
) -> dict[str, str]:
    with db.transaction() as conn:
        row = conn.execute(
            "SELECT * FROM credit_refunds WHERE id=?" + for_update(db.dialect), (refund_id,)
        ).fetchone()
        if not row or row["status"] not in ("approved", "paid"):
            raise _conflict("refund_not_approved")
        if not row["invoice_reversal"]:
            raise _conflict("red_invoice_not_required")
        old = conn.execute(
            "SELECT payload FROM audit_log WHERE target=? AND action='credits.refund.red_invoice'",
            (row["refund_no"],),
        ).fetchone()
        if old:
            if json.loads(old["payload"])["reference"] != reference:
                raise _conflict("already_registered")
        else:
            conn.execute(
                "INSERT INTO audit_log(ts,actor,action,target,payload) VALUES(?,?,'credits.refund.red_invoice',?,?)",
                (
                    now_ts(),
                    str(actor),
                    row["refund_no"],
                    json.dumps({"reference": reference, "amount": row["amount_micro_cny"]}),
                ),
            )
        return {"reference": reference}
