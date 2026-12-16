"""Activity reconciliation workbook. Conservation error is reported in micro-CNY."""

from __future__ import annotations

import io
from typing import Any

from openpyxl import Workbook

from octop.infra.credits.billing import (
    RESERVED_MICRO_CNY_SQL,
    expire_all_due,
    format_cny,
    format_precise_cny,
)
from octop.infra.db.pool import DatabasePool
from octop.infra.db.repos._base import now_ts
from octop.infra.errors import ErrorCode, MossworkError


def _totals() -> dict[str, int]:
    return dict.fromkeys(
        ("redeemed", "positive_adjust", "consumed", "expired", "negative_adjust"), 0
    )


def _add(totals: dict[str, int], kind: str, delta: int) -> None:
    if kind == "redeem":
        totals["redeemed"] += delta
    elif kind == "adjust":
        totals["positive_adjust" if delta > 0 else "negative_adjust"] += abs(delta)
    elif kind == "consume":
        totals["consumed"] -= delta
    elif kind == "expire":
        totals["expired"] -= delta


def reconciliation_campaigns(db: DatabasePool) -> list[dict[str, Any]]:
    with db.connect() as conn:
        rows = conn.execute("SELECT id, name, slug FROM promo_campaigns ORDER BY id DESC")
        return [dict(row) for row in rows.fetchall()]


def _report(
    db: DatabasePool,
    campaign_id: int | None,
    start: int | None,
    end: int | None,
    ledger_limit: int | None,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    as_of = now_ts()
    expire_all_due(db, as_of)
    scope, bounds = _window(campaign_id, None, None)
    window, params = _window(campaign_id, start, end)
    if campaign_id is None:
        # Personal wallet funds share the ledger but have no campaign.
        scope += " AND campaign_id IS NOT NULL"
        window += " AND campaign_id IS NOT NULL"
    with db.transaction() as conn:
        # Every sheet and both sides of the conservation equation must observe
        # the same commit, including when workers are charging wallets.
        if db.dialect == "postgresql":
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        campaign = (
            None
            if campaign_id is None
            else conn.execute(
                "SELECT slug FROM promo_campaigns WHERE id=?", (campaign_id,)
            ).fetchone()
        )
        if campaign_id is not None and campaign is None:
            raise MossworkError(ErrorCode.NOT_FOUND, "campaign not found")
        history = conn.execute(
            f"""SELECT user_id,kind,SUM(delta_micro_cny) AS delta FROM credit_ledger
                WHERE {scope} GROUP BY user_id,kind,CASE WHEN delta_micro_cny>0 THEN 1 ELSE 0 END""",
            bounds,
        ).fetchall()
        balances = conn.execute(
            f"""SELECT user_id,SUM(remaining_micro_cny) AS remaining,
                       SUM({RESERVED_MICRO_CNY_SQL}) AS reserved FROM credit_grants g
                WHERE {scope} GROUP BY user_id ORDER BY user_id""",
            bounds,
        ).fetchall()
        vouchers = conn.execute(
            f"""SELECT COUNT(*) AS issued, COUNT(claimed_at) AS claimed, COUNT(redeemed_at) AS redeemed,
                COALESCE(SUM(CASE WHEN status='expired' THEN 1 ELSE 0 END),0) AS expired,
                COALESCE(SUM(CASE WHEN status='revoked' THEN 1 ELSE 0 END),0) AS revoked,
                COALESCE(SUM(CASE WHEN status='unclaimed' THEN 1 ELSE 0 END),0) AS unclaimed
                FROM promo_vouchers WHERE {scope}""",
            bounds,
        ).fetchone()
        by_model = conn.execute(
            f"""SELECT model_ref,SUM(-delta_micro_cny) AS spent FROM credit_ledger
                WHERE {window} AND kind='consume' GROUP BY model_ref ORDER BY spent DESC,model_ref""",
            params,
        ).fetchall()
        window_rows = conn.execute(
            f"""SELECT kind, SUM(delta_micro_cny) AS delta FROM credit_ledger WHERE {window}
                GROUP BY kind,CASE WHEN delta_micro_cny>0 THEN 1 ELSE 0 END""",
            params,
        ).fetchall()
        order = (
            "ORDER BY created_at,id"
            if ledger_limit is None
            else "ORDER BY created_at DESC,id DESC LIMIT ?"
        )
        direction = "ASC" if ledger_limit is None else "DESC"
        query_params = params if ledger_limit is None else [*params, max(1, ledger_limit)]
        ledger = [
            dict(r)
            for r in conn.execute(
                f"""SELECT l.*, COALESCE(NULLIF(u.display_name, ''),u.username) AS user_name, u.phone AS user_phone
                    FROM (SELECT * FROM credit_ledger WHERE {window} {order}) l
                    LEFT JOIN users u ON u.id=l.user_id ORDER BY l.created_at {direction},l.id {direction}""",
                query_params,
            ).fetchall()
        ]
        sms = _sms_delivery(conn, campaign_id, start, end)
        # Pending usage has no funding grant yet. Account association makes it
        # discoverable in each relevant campaign without assigning money to it.
        issue_scope = (
            """AND EXISTS (SELECT 1 FROM credit_grants g
                           WHERE g.user_id=u.user_id AND g.campaign_id IS NOT NULL)"""
            if campaign_id is None
            else """
            AND (EXISTS (SELECT 1 FROM credit_ledger l WHERE l.usage_log_id=u.id AND l.campaign_id=?)
                 OR (NOT EXISTS (SELECT 1 FROM credit_ledger l WHERE l.usage_log_id=u.id AND l.campaign_id IS NOT NULL)
                     AND EXISTS (SELECT 1 FROM credit_grants g WHERE g.user_id=u.user_id AND g.campaign_id=?)))"""
        )
        issue_sql = f"""SELECT s.usage_log_id,u.user_id,s.model_ref,s.status,s.attempts,s.last_error,s.last_attempt_at,s.cost_micro_cny,s.charged_micro_cny,
                          COALESCE((SELECT -SUM(delta_micro_cny) FROM credit_ledger l
                                    WHERE l.usage_log_id=u.id AND l.kind='consume'),0) AS ledger_charge
                        FROM credit_usage_settlements s JOIN usage_log u ON u.id=s.usage_log_id
                        WHERE (s.status <> 'settled' OR s.cost_micro_cny <> s.charged_micro_cny OR
                               s.charged_micro_cny <> COALESCE((SELECT -SUM(delta_micro_cny) FROM credit_ledger l
                                             WHERE l.usage_log_id=u.id AND l.kind='consume'),0)) {issue_scope}"""
        issue_params = [] if campaign_id is None else [campaign_id, campaign_id]
        issues = [
            dict(r) for r in conn.execute(issue_sql + " ORDER BY u.id", issue_params).fetchall()
        ]

    window_totals = _totals()
    for row in window_rows:
        _add(window_totals, str(row["kind"]), int(row["delta"]))
    totals = _totals()
    by_user: dict[int, dict[str, int]] = {}
    for row in history:
        uid, kind, delta = int(row["user_id"]), str(row["kind"]), int(row["delta"])
        _add(totals, kind, delta)
        _add(by_user.setdefault(uid, _totals()), kind, delta)
    for balance in balances:
        user_totals = by_user.setdefault(int(balance["user_id"]), _totals())
        user_totals["remaining"] = int(balance["remaining"])
        user_totals["reserved"] = int(balance["reserved"])
        user_totals["available"] = user_totals["remaining"] - user_totals["reserved"]
    remaining = sum(int(b["remaining"]) for b in balances)
    reserved = sum(int(b["reserved"]) for b in balances)
    issued = totals["redeemed"] + totals["positive_adjust"]
    # Include grant-side debt repayments, whose offset belongs to the wallet.
    delta = sum(int(row["delta"]) for row in history)
    overview = {
        "campaign_id": campaign_id,
        "campaign_slug": "" if campaign is None else str(campaign["slug"]),
        **{name + "_micro_cny": amount for name, amount in totals.items()},
        "active_remaining_micro_cny": remaining,
        "reserved_micro_cny": reserved,
        "available_micro_cny": remaining - reserved,
        "ledger_delta_micro_cny": delta,
        "as_of": as_of,
        "window_start": start,
        "window_end": end,
        **{"window_" + name + "_micro_cny": amount for name, amount in window_totals.items()},
        "window_delta_micro_cny": sum(int(row["delta"]) for row in window_rows),
        "conservation_error_micro_cny": delta - remaining,
        "conservation_ok": delta == remaining,
        "issued_cny": format_cny(issued),
        "remaining_cny": format_cny(remaining),
        "consumed_cny": format_cny(totals["consumed"]),
        "claim_rate": vouchers["claimed"] / vouchers["issued"] if vouchers["issued"] else None,
        "redemption_rate": vouchers["redeemed"] / vouchers["claimed"]
        if vouchers["claimed"]
        else None,
        **{
            k + "_count": int(vouchers[k])
            for k in ("issued", "claimed", "redeemed", "expired", "revoked", "unclaimed")
        },
        "unsettled_count": sum(r["status"] != "settled" for r in issues),
        "settlement_anomaly_count": sum(
            r["status"] != "pending" or bool(r["last_error"]) for r in issues
        ),
        **sms,
    }
    visible_issues = issues if ledger_limit is None else issues[: max(1, ledger_limit)]
    overview["settlement_issues"] = visible_issues
    users = [
        {
            "user_id": uid,
            **{k + "_micro_cny": user[k] for k in totals},
            "remaining_micro_cny": user.get("remaining", 0),
            "reserved_micro_cny": user.get("reserved", 0),
            "available_micro_cny": user.get("available", 0),
            "remaining_cny": format_precise_cny(user.get("remaining", 0)),
        }
        for uid, user in sorted(by_user.items())
    ]
    models = [
        {
            "model_ref": row["model_ref"],
            "spent_micro_cny": int(row["spent"]),
            "spent_cny": format_precise_cny(int(row["spent"])),
        }
        for row in by_model
    ]
    return overview, users, models, ledger


def build_reconciliation_xlsx(
    db: DatabasePool, *, campaign_id: int | None, start: int | None, end: int | None
) -> bytes:
    overview, users, models, ledger = _report(db, campaign_id, start, end, None)
    book = Workbook()
    sheet = book.active
    sheet.title = "overview"
    sheet.append(["field", "value"])
    for key, value in overview.items():
        if key != "settlement_issues":
            sheet.append([key, value])
    if overview["settlement_issues"]:
        sheet.append([])
        columns = list(overview["settlement_issues"][0])
        sheet.append(columns)
        for issue in overview["settlement_issues"]:
            sheet.append([issue[k] for k in columns])
    tables = [
        (
            "balances",
            [
                "user_id",
                "remaining_micro_cny",
                "remaining_cny",
                "reserved_micro_cny",
                "available_micro_cny",
                *(k + "_micro_cny" for k in _totals()),
            ],
            users,
        ),
        ("models", ["model_ref", "spent_micro_cny", "spent_cny"], models),
        (
            "ledger",
            [
                "id",
                "user_id",
                "campaign_id",
                "grant_id",
                "kind",
                "delta_micro_cny",
                "balance_after_micro_cny",
                "model_ref",
                "pricing_id",
                "usage_log_id",
                "created_at",
                "meta_json",
            ],
            ledger,
        ),
    ]
    for title, headers, rows in tables:
        sheet = book.create_sheet(title)
        sheet.append(headers)
        for row in rows:
            sheet.append([row.get(key) for key in headers])
    # Spreadsheet applications must treat database text (e.g. a model name) as text.
    for sheet in book:
        for cells in sheet.iter_rows():
            for cell in cells:
                if cell.data_type == "f":
                    cell.data_type = "s"
    blob = io.BytesIO()
    book.save(blob)
    return blob.getvalue()


def reconciliation_overview(
    db: DatabasePool,
    *,
    campaign_id: int | None,
    start: int | None,
    end: int | None,
    ledger_limit: int = 80,
    include_phone: bool = True,
) -> dict[str, Any]:
    overview, _, _, ledger = _report(db, campaign_id, start, end, ledger_limit)
    if not include_phone:
        for row in ledger:
            row.pop("user_phone", None)
    return {
        **overview,
        "ledger": [
            {**r, "delta_cny": format_precise_cny(int(r["delta_micro_cny"]))} for r in ledger
        ],
    }


def reconciliation_filename(slug: str | None, day: str) -> str:
    """PRD workbook name: ``reconciliation_{slug}_{YYYYMMDD}.xlsx``.

    A global export uses ``reconciliation_all_{YYYYMMDD}.xlsx``.
    """
    stamp = day if len(day) == 8 and day.isdigit() else "00000000"
    if not slug:
        return f"reconciliation_all_{stamp}.xlsx"
    safe = "".join(ch for ch in slug if ch.isalnum() or ch in "-_") or "campaign"
    return f"reconciliation_{safe}_{stamp}.xlsx"


def reconciliation_download_name(db: DatabasePool, campaign_id: int | None, day: str) -> str:
    slug = None
    if campaign_id is not None:
        with db.connect() as conn:
            row = conn.execute(
                "SELECT slug FROM promo_campaigns WHERE id = ?", (campaign_id,)
            ).fetchone()
        if row is None:
            raise MossworkError(ErrorCode.NOT_FOUND, "campaign not found")
        slug = str(row["slug"])
    return reconciliation_filename(slug, day)


def _sms_delivery(
    conn: Any, campaign_id: int | None, start: int | None, end: int | None
) -> dict[str, Any]:
    window, params = _window(campaign_id, start, end)
    sms_window = window.replace("created_at", "sent_at")
    row = conn.execute(
        f"""SELECT SUM(CASE WHEN status='ok' THEN 1 ELSE 0 END) AS ok_n,
                  SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END) AS failed_n
            FROM phone_sms_sends WHERE {sms_window}""",
        params,
    ).fetchone()
    ok = 0 if row is None or row["ok_n"] is None else int(row["ok_n"])
    failed = 0 if row is None or row["failed_n"] is None else int(row["failed_n"])
    finished = ok + failed
    return {
        "sms_ok": ok,
        "sms_failed": failed,
        "sms_success_rate": None if finished == 0 else ok / finished,
    }


def _window(campaign_id: int | None, start: int | None, end: int | None) -> tuple[str, list[Any]]:
    clauses = ["1 = 1"]
    params: list[Any] = []
    if campaign_id is not None:
        clauses.append("campaign_id = ?")
        params.append(campaign_id)
    if start is not None:
        clauses.append("created_at >= ?")
        params.append(start)
    if end is not None:
        clauses.append("created_at <= ?")
        params.append(end)
    return " AND ".join(clauses), params
