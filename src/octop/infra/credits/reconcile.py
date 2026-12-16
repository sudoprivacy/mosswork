"""Activity reconciliation workbook. Conservation error is reported in micro-CNY."""

from __future__ import annotations

import io
import json
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter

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
                "SELECT slug, name FROM promo_campaigns WHERE id=?", (campaign_id,)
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
        holder_ids = sorted(
            {int(r["user_id"]) for r in history} | {int(r["user_id"]) for r in balances}
        )
        holders: dict[int, tuple[str, Any]] = {}
        if holder_ids:
            marks = ",".join("?" for _ in holder_ids)
            for r in conn.execute(
                f"""SELECT id, COALESCE(NULLIF(display_name, ''),username) AS user_name, phone
                    FROM users WHERE id IN ({marks})""",
                holder_ids,
            ).fetchall():
                holders[int(r["id"])] = (str(r["user_name"]), r["phone"])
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
        "campaign_name": "" if campaign is None else str(campaign["name"]),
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
            "user_name": holders.get(uid, ("", None))[0],
            "user_phone": holders.get(uid, ("", None))[1],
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


_HEADER_FILL = PatternFill("solid", fgColor="F5EFE7")
_SECTION_FILL = PatternFill("solid", fgColor="FBE9DC")
_YUAN_FMT = "#,##0.00######"
_KIND_LABELS = {"redeem": "兑换", "consume": "消费", "expire": "过期", "adjust": "调账"}
_SETTLEMENT_LABELS = {
    "pending": "待结算",
    "missing_price": "缺定价",
    "legacy_review": "待复核",
    "settled": "已结算",
}


def _zone(name: str | None) -> ZoneInfo:
    try:
        return ZoneInfo(name) if name else ZoneInfo("UTC")
    except ZoneInfoNotFoundError:
        return ZoneInfo("UTC")


def _local_time(ts: Any, zone: ZoneInfo) -> str:
    try:
        return datetime.fromtimestamp(int(ts), zone).strftime("%Y-%m-%d %H:%M:%S")
    except (OverflowError, OSError, ValueError):
        return str(ts)


def _yuan(micro: Any) -> float:
    return round(int(micro) / 1_000_000, 6)


def _meta_note(raw: Any) -> str:
    try:
        data = json.loads(str(raw or "{}"))
    except ValueError:
        return str(raw or "")
    if not isinstance(data, dict) or not data:
        return ""
    return "；".join(f"{k}={v}" for k, v in data.items())


def _write_header(sheet: Any, row: int, headers: list[str]) -> None:
    for col, title in enumerate(headers, start=1):
        cell = sheet.cell(row=row, column=col, value=title)
        cell.font = Font(bold=True)
        cell.fill = _HEADER_FILL


def _write_table(
    sheet: Any,
    headers: list[str],
    rows: list[dict[str, Any]],
    columns: list[tuple[str, Any, str | None]],
    *,
    start_row: int = 1,
) -> int:
    """Write a header plus data rows; ``columns`` are (header, getter, number_format)."""
    _write_header(sheet, start_row, headers)
    row_idx = start_row + 1
    for row in rows:
        for col, (_, getter, fmt) in enumerate(columns, start=1):
            value = getter(row)
            cell = sheet.cell(row=row_idx, column=col, value=value)
            if fmt and isinstance(value, (int, float)):
                cell.number_format = fmt
        row_idx += 1
    return row_idx


def _autosize(sheet: Any, *, max_width: int = 60) -> None:
    for column in sheet.columns:
        width = 0
        for cell in column:
            text = "" if cell.value is None else str(cell.value)
            length = sum(2 if ord(ch) > 127 else 1 for ch in text)
            width = max(width, length)
        sheet.column_dimensions[get_column_letter(column[0].column)].width = min(
            max_width, max(10, width + 2)
        )


def _overview_sections(
    overview: dict[str, Any], zone: ZoneInfo, start: int | None, end: int | None
) -> list[tuple[Any, ...]]:
    name = str(overview.get("campaign_name") or "")
    slug = str(overview.get("campaign_slug") or "")
    if name or slug:
        campaign_label = f"{name}（标识：{slug}）" if name and slug else name or slug
    else:
        campaign_label = "全部活动"
    if start is None and end is None:
        window_label = "全部时间"
    else:
        lo = _local_time(start, zone) if start is not None else "最早"
        hi = _local_time(end, zone) if end is not None else "最新"
        window_label = f"{lo} ~ {hi}"

    def money(key: str) -> tuple[float, str]:
        return (_yuan(overview[key]), _YUAN_FMT)

    def pct(rate: Any) -> Any:
        return "—" if rate is None else float(rate)

    issued = int(overview["redeemed_micro_cny"]) + int(overview["positive_adjust_micro_cny"])
    rows: list[tuple[Any, ...]] = [
        ("section", "基本信息"),
        ("活动", campaign_label, None),
        ("统计时间范围", window_label, None),
        ("统计截至", _local_time(overview["as_of"], zone), None),
        ("section", "券与核销"),
        ("发行张数", int(overview["issued_count"]), None),
        ("已领取", int(overview["claimed_count"]), None),
        ("已核销", int(overview["redeemed_count"]), None),
        ("已过期", int(overview["expired_count"]), None),
        ("已作废", int(overview["revoked_count"]), None),
        ("未领取", int(overview["unclaimed_count"]), None),
        ("领取率（已领 / 发行）", pct(overview["claim_rate"]), "0.0%"),
        ("核销率（已核销 / 已领）", pct(overview["redemption_rate"]), "0.0%"),
        ("section", "额度守恒（元）"),
        ("累计发放", _yuan(issued), _YUAN_FMT),
        ("　其中：兑换入账", *money("redeemed_micro_cny")),
        ("　其中：正向调账", *money("positive_adjust_micro_cny")),
        ("已消费", *money("consumed_micro_cny")),
        ("已过期", *money("expired_micro_cny")),
        ("负向调账", *money("negative_adjust_micro_cny")),
        ("账本净额", *money("ledger_delta_micro_cny")),
        ("当前剩余", *money("active_remaining_micro_cny")),
        ("已预留", *money("reserved_micro_cny")),
        ("当前可用", *money("available_micro_cny")),
        ("守恒校验", "通过" if overview["conservation_ok"] else "未通过", None),
        ("守恒差额", *money("conservation_error_micro_cny")),
        ("section", "本期流水（元）"),
        ("本期兑换入账", *money("window_redeemed_micro_cny")),
        ("本期正向调账", *money("window_positive_adjust_micro_cny")),
        ("本期消费", *money("window_consumed_micro_cny")),
        ("本期过期", *money("window_expired_micro_cny")),
        ("本期负向调账", *money("window_negative_adjust_micro_cny")),
        ("本期净变动", *money("window_delta_micro_cny")),
        ("section", "短信发送"),
        ("发送成功", int(overview["sms_ok"]), None),
        ("发送失败", int(overview["sms_failed"]), None),
        ("成功率", pct(overview["sms_success_rate"]), "0.0%"),
        ("section", "结算异常"),
        ("未结算笔数", int(overview["unsettled_count"]), None),
        ("结算异常笔数", int(overview["settlement_anomaly_count"]), None),
    ]
    return rows


def _write_overview_sheet(
    sheet: Any, overview: dict[str, Any], zone: ZoneInfo, start: int | None, end: int | None
) -> None:
    sheet["A1"] = "活动与额度对账报表"
    sheet["A1"].font = Font(bold=True, size=14)
    row_idx = 3
    for row in _overview_sections(overview, zone, start, end):
        if row[0] == "section":
            sheet.cell(row=row_idx, column=1, value=row[1]).font = Font(bold=True)
            for col in (1, 2):
                sheet.cell(row=row_idx, column=col).fill = _SECTION_FILL
            row_idx += 1
            continue
        label, value, fmt = row
        sheet.cell(row=row_idx, column=1, value=label)
        cell = sheet.cell(row=row_idx, column=2, value=value)
        if fmt and isinstance(value, (int, float)):
            cell.number_format = fmt
        row_idx += 1
    issues = overview.get("settlement_issues") or []
    if issues:
        columns: list[tuple[str, Any, str | None]] = [
            ("用量记录ID", lambda r: r.get("usage_log_id"), None),
            ("用户ID", lambda r: r.get("user_id"), None),
            ("模型", lambda r: r.get("model_ref"), None),
            (
                "状态",
                lambda r: _SETTLEMENT_LABELS.get(str(r.get("status")), str(r.get("status"))),
                None,
            ),
            ("尝试次数", lambda r: r.get("attempts"), None),
            ("最近错误", lambda r: r.get("last_error"), None),
            (
                "最近尝试时间",
                lambda r: (
                    _local_time(r["last_attempt_at"], zone)
                    if r.get("last_attempt_at") is not None
                    else ""
                ),
                None,
            ),
            (
                "应付（元）",
                lambda r: (
                    _yuan(r["cost_micro_cny"]) if r.get("cost_micro_cny") is not None else None
                ),
                _YUAN_FMT,
            ),
            (
                "已扣（元）",
                lambda r: (
                    _yuan(r["charged_micro_cny"])
                    if r.get("charged_micro_cny") is not None
                    else None
                ),
                _YUAN_FMT,
            ),
            ("账本已扣（元）", lambda r: _yuan(r["ledger_charge"]), _YUAN_FMT),
        ]
        row_idx = _write_table(
            sheet,
            [c[0] for c in columns],
            issues,
            columns,
            start_row=row_idx + 1,
        )


def build_reconciliation_xlsx(
    db: DatabasePool,
    *,
    campaign_id: int | None,
    start: int | None,
    end: int | None,
    tz: str | None = None,
) -> bytes:
    overview, users, models, ledger = _report(db, campaign_id, start, end, None)
    zone = _zone(tz)
    book = Workbook()
    _write_overview_sheet(book.active, overview, zone, start, end)
    book.active.title = "概览"

    balances_sheet = book.create_sheet("用户余额")
    balance_columns: list[tuple[str, Any, str | None]] = [
        ("用户ID", lambda r: r.get("user_id"), None),
        ("用户名", lambda r: r.get("user_name") or "", None),
        ("手机号", lambda r: r.get("user_phone") or "", None),
        ("当前剩余（元）", lambda r: _yuan(r.get("remaining_micro_cny", 0)), _YUAN_FMT),
        ("已预留（元）", lambda r: _yuan(r.get("reserved_micro_cny", 0)), _YUAN_FMT),
        ("当前可用（元）", lambda r: _yuan(r.get("available_micro_cny", 0)), _YUAN_FMT),
        ("兑换入账（元）", lambda r: _yuan(r.get("redeemed_micro_cny", 0)), _YUAN_FMT),
        ("正向调账（元）", lambda r: _yuan(r.get("positive_adjust_micro_cny", 0)), _YUAN_FMT),
        ("已消费（元）", lambda r: _yuan(r.get("consumed_micro_cny", 0)), _YUAN_FMT),
        ("已过期（元）", lambda r: _yuan(r.get("expired_micro_cny", 0)), _YUAN_FMT),
        ("负向调账（元）", lambda r: _yuan(r.get("negative_adjust_micro_cny", 0)), _YUAN_FMT),
    ]
    _write_table(balances_sheet, [c[0] for c in balance_columns], users, balance_columns)
    balances_sheet.freeze_panes = "A2"

    models_sheet = book.create_sheet("模型消费")
    model_columns: list[tuple[str, Any, str | None]] = [
        ("模型", lambda r: r.get("model_ref"), None),
        ("已消费（元）", lambda r: _yuan(r.get("spent_micro_cny", 0)), _YUAN_FMT),
    ]
    _write_table(models_sheet, [c[0] for c in model_columns], models, model_columns)
    models_sheet.freeze_panes = "A2"

    ledger_sheet = book.create_sheet("账本流水")
    ledger_columns: list[tuple[str, Any, str | None]] = [
        ("流水ID", lambda r: r.get("id"), None),
        ("时间", lambda r: _local_time(r["created_at"], zone), None),
        ("用户ID", lambda r: r.get("user_id"), None),
        ("用户名", lambda r: r.get("user_name") or "", None),
        ("手机号", lambda r: r.get("user_phone") or "", None),
        ("活动ID", lambda r: r.get("campaign_id"), None),
        ("类型", lambda r: _KIND_LABELS.get(str(r.get("kind")), str(r.get("kind"))), None),
        ("金额（元）", lambda r: _yuan(r.get("delta_micro_cny", 0)), _YUAN_FMT),
        ("变动后余额（元）", lambda r: _yuan(r.get("balance_after_micro_cny", 0)), _YUAN_FMT),
        ("模型", lambda r: r.get("model_ref") or "", None),
        ("定价ID", lambda r: r.get("pricing_id"), None),
        ("用量记录ID", lambda r: r.get("usage_log_id"), None),
        ("备注", lambda r: _meta_note(r.get("meta_json")), None),
    ]
    _write_table(ledger_sheet, [c[0] for c in ledger_columns], ledger, ledger_columns)
    ledger_sheet.freeze_panes = "A2"

    for sheet in book:
        _autosize(sheet)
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
    safe = "".join(ch for ch in slug if ch.isascii() and (ch.isalnum() or ch in "-_")) or "campaign"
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
