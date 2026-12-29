"""Apply a verified payment webhook exactly once."""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Mapping
from typing import Any

import httpx

from octop.config import FuiouSettings
from octop.infra.credits.billing import for_update
from octop.infra.credits.recharge import RechargeService
from octop.infra.db.pool import DatabasePool
from octop.infra.db.repos._base import now_ts
from octop.infra.errors import ErrorCode, MossworkError
from octop.infra.payments import (
    MOCK_CHANNELS,
    PaymentProvider,
    PaymentStatus,
    RefundPending,
    mock_secret,
    provider_for,
    with_checkout,
)
from octop.infra.payments.fuiou import METHODS as FUIOU_METHODS
from octop.infra.payments.fuiou import FuiouRefundError

logger = logging.getLogger(__name__)


def apply_webhook(
    db: DatabasePool,
    provider_code: str,
    headers: Mapping[str, str],
    body: bytes,
    *,
    secret: bytes | None = None,
    secret_repo: Any | None = None,
    fuiou_config: FuiouSettings = None,
    now: int | None = None,
) -> dict[str, str]:
    ts = now if now is not None else now_ts()
    provider: PaymentProvider = provider_for(
        provider_code, db, secret_repo, fuiou_config=fuiou_config
    )
    signing_secret = (
        secret
        if secret is not None
        else mock_secret(secret_repo)
        if provider_code in MOCK_CHANNELS
        else b""
    )
    if provider_code in MOCK_CHANNELS and not signing_secret:
        raise MossworkError(
            ErrorCode.PAYMENT_SIGNATURE_INVALID, "webhook secret is empty", status=401
        )
    try:
        event = provider.parse_webhook(headers, body, secret=signing_secret)
    except MossworkError:
        _record_webhook(db, provider_code, "unsigned", "", 0, "rejected", ts, alert=True)
        raise
    if provider_code in FUIOU_METHODS and event.paid:
        # The notification is encrypted to our public key. Confirm payment independently
        # over the merchant HTTPS connection before posting or reversing any money.
        with db.connect() as conn:
            stored = conn.execute(
                "SELECT * FROM recharge_orders WHERE order_no=? AND method=? AND channel='online'",
                (event.order_no, provider_code),
            ).fetchone()
            duplicate = conn.execute(
                "SELECT result FROM payment_webhook_events WHERE provider=? AND event_id=?",
                (provider_code, event.event_id),
            ).fetchone()
        if stored is None:
            raise MossworkError(ErrorCode.NOT_FOUND, "Unknown recharge order")
        if duplicate and duplicate["result"] in {"processed", "paid_after_close"}:
            return {"result": "duplicate"}
        if event.amount_micro_cny != stored["principal_micro_cny"]:
            raise MossworkError(
                ErrorCode.PAYMENT_AMOUNT_MISMATCH, "Payment amount mismatch", status=409
            )
        verified = provider.query(stored)
        if not verified.paid or verified.amount_micro_cny != event.amount_micro_cny:
            raise MossworkError(
                ErrorCode.RECHARGE_STATE_INVALID, "Payment is not confirmed", status=503
            )
    service = RechargeService(db)
    with db.transaction() as conn:
        order = conn.execute(
            "SELECT * FROM recharge_orders WHERE order_no = ?" + for_update(db.dialect),
            (event.order_no,),
        ).fetchone()
        existing = conn.execute(
            "SELECT result FROM payment_webhook_events WHERE provider = ? AND event_id = ?",
            (provider_code, event.event_id),
        ).fetchone()
        if existing is not None:
            return {"result": "duplicate"}
        mismatch = False
        if order is None or order["method"] != provider_code or order["channel"] != "online":
            conn.execute(
                """
                INSERT INTO payment_webhook_events(provider, event_id, order_no, verified, result, received_at)
                VALUES (?, ?, ?, 1, 'rejected', ?)
                """,
                (provider_code, event.event_id, event.order_no, ts),
            )
            return {"result": "rejected"}
        if (
            int(order["principal_micro_cny"]) != event.amount_micro_cny
            or str(order["currency"]) != event.currency
        ):
            mismatch = True
        closed_paid = str(order["status"]) == "closed" and event.paid
        if closed_paid:
            recorded = "paid_after_close"
        elif mismatch:
            recorded = "mismatch"
        else:
            recorded = "processed"
        conn.execute(
            """
            INSERT INTO payment_webhook_events(provider, event_id, order_no, verified, result, received_at)
            VALUES (?, ?, ?, 1, ?, ?)
            """,
            (provider_code, event.event_id, event.order_no, recorded, ts),
        )
        if closed_paid:
            conn.execute(
                "INSERT INTO audit_log(ts, actor, action, target, payload) VALUES (?, ?, ?, ?, ?)",
                (
                    ts,
                    "webhook",
                    "credits.payment.paid_after_close",
                    event.order_no,
                    json.dumps({"event_id": event.event_id, "amount_mismatch": mismatch}),
                ),
            )
            if not mismatch:
                remote_no = (
                    "RF"
                    + hashlib.sha256((provider_code + event.provider_txn_id).encode()).hexdigest()[
                        :28
                    ]
                )
                conn.execute(
                    """INSERT INTO credit_refunds(order_id,user_id,amount_micro_cny,payout_method,status,reason,refund_no,idempotency_key,requested_by,created_at)
                                VALUES(?,?,?,'original','approved','paid_after_close',?,?,?,?) ON CONFLICT(idempotency_key) DO NOTHING""",
                    (
                        order["id"],
                        order["user_id"],
                        event.amount_micro_cny,
                        remote_no,
                        remote_no,
                        order["user_id"],
                        ts,
                    ),
                )
                conn.execute(
                    "UPDATE recharge_orders SET payment_ref=? WHERE id=? AND payment_ref IS NULL",
                    (event.provider_txn_id, order["id"]),
                )
            return {"result": "paid_after_close"}
        if mismatch:
            _alert_once(
                conn,
                now=ts,
                target=event.order_no,
                result="mismatch",
                window=3600,
                payload={"result": "mismatch", "event_id": event.event_id},
            )
        elif str(order["status"]) == "pending" and event.paid:
            conn.execute(
                """
                UPDATE recharge_orders
                SET status = 'paid', payment_ref = ?, paid_at = ?, updated_at = ?
                WHERE id = ? AND status = 'pending'
                """,
                (event.provider_txn_id, ts, ts, int(order["id"])),
            )
            conn.execute(
                """
                UPDATE payment_transactions
                SET status = 'paid', channel_status='paid', provider_txn_id = ?, updated_at = ?
                WHERE order_id = ? AND kind = 'payment'
                """,
                (event.provider_txn_id, ts, int(order["id"])),
            )
            service.credit(int(order["id"]), actor="webhook", now=ts, conn=conn)
            return {"result": "processed"}
        else:
            return {"result": "ignored"}
    if mismatch:
        raise MossworkError(
            ErrorCode.PAYMENT_AMOUNT_MISMATCH, "payment amount mismatch", status=409
        )
    return {"result": "processed"}


def _record_webhook(
    db: DatabasePool,
    provider: str,
    event_id: str,
    order_no: str,
    verified: int,
    result: str,
    now: int,
    *,
    alert: bool,
) -> None:
    """Commit webhook evidence even when the charging transaction is aborted."""
    with db.transaction() as conn:
        conn.execute(
            """
            INSERT INTO payment_webhook_events(provider, event_id, order_no, verified, result, received_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(provider, event_id) DO UPDATE SET result = excluded.result
            """,
            (provider, event_id, order_no, verified, result, now),
        )
        if alert:
            _alert_once(
                conn,
                now=now,
                target=f"{provider}:signature",
                result=result,
                window=60,
                payload={"provider": provider, "result": result, "event_id": event_id},
            )


def _alert_once(
    conn: Any,
    *,
    now: int,
    target: str,
    result: str,
    window: int,
    payload: dict[str, Any],
) -> None:
    """Skip a repeat payment alert for the same target inside ``window`` seconds."""
    marker = f'"result": "{result}"'
    recent = conn.execute(
        """
        SELECT id FROM audit_log
        WHERE action = 'credits.payment.alert' AND target = ? AND ts >= ? AND payload LIKE ?
        """,
        (target, now - window, f"%{marker}%"),
    ).fetchone()
    if recent is not None:
        return
    conn.execute(
        "INSERT INTO audit_log(ts, actor, action, target, payload) VALUES (?, ?, ?, ?, ?)",
        (now, "webhook", "credits.payment.alert", target, json.dumps(payload)),
    )


def _recorded_status(db: DatabasePool, order_id: int) -> PaymentStatus:
    with db.connect() as conn:
        txn = conn.execute(
            """
            SELECT status, amount_minor, provider_txn_id FROM payment_transactions
            WHERE order_id = ? AND kind = 'payment'
            ORDER BY id DESC LIMIT 1
            """,
            (order_id,),
        ).fetchone()
    if txn is None:
        return PaymentStatus(paid=False, closed=False, amount_micro_cny=0, provider_txn_id="")
    return PaymentStatus(
        paid=str(txn["status"]) == "paid",
        closed=str(txn["status"]) == "closed",
        amount_micro_cny=int(txn["amount_minor"]),
        provider_txn_id=str(txn["provider_txn_id"] or ""),
    )


def sweep_pending(
    db: DatabasePool,
    *,
    now: int | None = None,
    secret_repo: Any | None = None,
    fuiou_config: FuiouSettings = None,
) -> int:
    """Close unpaid online orders after their expiry. Paid orders are never closed."""
    ts = now if now is not None else now_ts()
    with db.connect() as conn:
        rows = conn.execute(
            """
            SELECT * FROM recharge_orders
            WHERE channel = 'online' AND status = 'pending' AND expire_at IS NOT NULL AND (created_at <= ? OR expire_at <= ?)
            """,
            (ts, ts),
        ).fetchall()
    closed = 0
    for row in rows:
        try:
            provider = provider_for(str(row["method"]), db, secret_repo, fuiou_config=fuiou_config)
        except MossworkError:
            continue
        with db.connect() as conn:
            remote = with_checkout(conn, row)
        if not remote["checkout_id"] and row["method"] not in (*MOCK_CHANNELS, *FUIOU_METHODS):
            continue
        try:
            status = provider.query(remote)
        except (MossworkError, httpx.HTTPError):
            logger.warning("Payment query deferred for order %s", row["order_no"])
            continue
        if status.paid:
            if status.amount_micro_cny != row["principal_micro_cny"]:
                _record_webhook(
                    db,
                    str(row["method"]),
                    "query-mismatch-" + row["order_no"],
                    row["order_no"],
                    0,
                    "mismatch",
                    ts,
                    alert=True,
                )
                continue
            RechargeService(db).credit_if_channel_paid(
                int(row["id"]),
                provider_txn_id=status.provider_txn_id or f"query-{row['order_no']}",
                actor="query",
                now=ts,
            )
            continue
        if ts < row["expire_at"] and not (row["method"] in FUIOU_METHODS and status.closed):
            continue
        with db.transaction() as conn:
            updated = conn.execute(
                """
                UPDATE recharge_orders
                SET status = 'closed', closed_at = ?, updated_at = ?
                WHERE id = ? AND status = 'pending'
                """,
                (ts, ts, int(row["id"])),
            )
            closed += int(updated.rowcount or 0)
            if updated.rowcount and not status.closed:
                provider.close(remote)
    return closed


def cancel_online(
    db: DatabasePool,
    user_id: int,
    order_no: str,
    *,
    secret_repo: Any | None = None,
    fuiou_config: FuiouSettings = None,
) -> dict[str, Any]:
    ts = now_ts()
    with db.transaction() as conn:
        order = conn.execute(
            "SELECT * FROM recharge_orders WHERE user_id=? AND order_no=?" + for_update(db.dialect),
            (user_id, order_no),
        ).fetchone()
        if not order:
            raise MossworkError(ErrorCode.NOT_FOUND, "recharge order not found")
        if order["channel"] != "online" or order["status"] not in ("pending", "closed"):
            raise MossworkError(
                ErrorCode.RECHARGE_STATE_INVALID, "cannot cancel paid order", status=409
            )
        if order["status"] == "pending":
            payment = conn.execute(
                "SELECT channel_status FROM payment_transactions WHERE order_id=? AND kind='payment'"
                + for_update(db.dialect),
                (order["id"],),
            ).fetchone()
            if payment and payment["channel_status"] == "paid":
                raise MossworkError(
                    ErrorCode.RECHARGE_STATE_INVALID, "payment already received", status=409
                )
            gateway = provider_for(order["method"], db, secret_repo, fuiou_config=fuiou_config)
            remote = with_checkout(conn, order)
            if order["method"] not in MOCK_CHANNELS and gateway.query(remote).paid:
                raise MossworkError(
                    ErrorCode.RECHARGE_STATE_INVALID, "payment already received", status=409
                )
            gateway.close(remote)
            conn.execute(
                "UPDATE payment_transactions SET status='closed',channel_status='closed',updated_at=? WHERE order_id=? AND kind='payment'",
                (ts, order["id"]),
            )
            conn.execute(
                "UPDATE recharge_orders SET status='closed',closed_at=?,updated_at=? WHERE id=?",
                (ts, ts, order["id"]),
            )
    return {"order_no": order_no, "status": "closed"}


def _hold_for_review(
    conn: Any, order: Any, refund: Any, error: FuiouRefundError, ts: int
) -> dict[str, Any]:
    # The merchant reference is also the query key. Never infer a final outcome
    # from a duplicate submission or an unsuccessful lookup.
    number = refund["refund_no"]
    conn.execute(
        "UPDATE credit_refunds SET status='processing',payout_ref=? WHERE id=?",
        (number, refund["id"]),
    )
    row = conn.execute(
        """INSERT INTO payment_transactions(
               order_id,provider,provider_txn_id,kind,amount_minor,currency,status,channel_status,raw_json,created_at,updated_at)
           VALUES(?,?,?,'refund',?,'CNY','review',?,?,?,?)
           ON CONFLICT(provider,provider_txn_id,kind) DO UPDATE SET
               updated_at=excluded.updated_at, status='review',
               raw_json=CASE WHEN payment_transactions.status='review'
                   THEN payment_transactions.raw_json ELSE excluded.raw_json END,
               channel_status=CASE WHEN payment_transactions.status='review'
                   THEN payment_transactions.channel_status ELSE excluded.channel_status END
           WHERE payment_transactions.order_id=excluded.order_id
             AND payment_transactions.status IN ('review','processing')
           RETURNING channel_status,raw_json""",
        (
            order["id"],
            order["method"],
            number,
            refund["amount_micro_cny"],
            error.reason,
            json.dumps(error.responses, ensure_ascii=False),
            ts,
            ts,
        ),
    ).fetchone()
    if row is None:
        raise MossworkError.localized(ErrorCode.RECHARGE_STATE_INVALID, status=409)
    return {
        "id": refund["id"],
        "status": "processing",
        "payout_ref": number,
        "review_reason": row["channel_status"],
        "review_responses": json.loads(row["raw_json"]),
    }


def pay_original_refund(
    db: DatabasePool,
    refund_id: int,
    actor_id: int,
    *,
    query_only: bool = False,
    secret_repo: Any | None = None,
    fuiou_config: FuiouSettings = None,
) -> dict[str, Any]:
    ts = now_ts()
    with db.transaction() as conn:
        refund = conn.execute(
            "SELECT * FROM credit_refunds WHERE id=?" + for_update(db.dialect), (refund_id,)
        ).fetchone()
        if refund is None:
            raise MossworkError(ErrorCode.NOT_FOUND, "refund not found")
        if refund["status"] == "paid":
            return {"id": refund_id, "status": "paid", "payout_ref": refund["payout_ref"]}
        order = conn.execute(
            "SELECT * FROM recharge_orders WHERE id=?", (refund["order_id"],)
        ).fetchone()
        if (
            refund["status"] not in {"approved", "processing"}
            or (query_only and refund["status"] != "processing")
            or refund["payout_method"] != "original"
            or order["channel"] != "online"
        ):
            raise MossworkError(
                ErrorCode.RECHARGE_STATE_INVALID,
                "original payout unavailable",
                status=409,
                details={"billing_issue": "original_payout_unavailable"},
            )
        order = {
            **dict(order),
            "refund_created_at": refund["created_at"],
            "refund_amount_micro_cny": refund["amount_micro_cny"],
        }
        provider = provider_for(order["method"], db, secret_repo, fuiou_config=fuiou_config)
        receipt = refund["payout_ref"]
        if refund["status"] == "processing":
            if not receipt:
                raise MossworkError.localized(ErrorCode.RECHARGE_STATE_INVALID, status=409)
            try:
                state = provider.query_refund(order, str(refund["refund_no"]), str(receipt))
            except FuiouRefundError as exc:
                if exc.reason == "unknown":
                    raise
                return _hold_for_review(conn, order, refund, exc, ts)
            updated = conn.execute(
                """UPDATE payment_transactions SET status=?,channel_status=?,updated_at=?
                   WHERE order_id=? AND provider=? AND provider_txn_id=? AND kind='refund'
                     AND status IN ('review','processing')""",
                (state, state, ts, order["id"], order["method"], receipt),
            )
            if state != "paid":
                if state == "failed":
                    RechargeService(db).fail_original_refund(conn, refund, actor_id, ts)
                return {"id": refund_id, "status": state, "payout_ref": receipt}
            reference = str(receipt)
            recorded = updated.rowcount == 1
        else:
            recorded = False
            pending_ref = None
            try:
                reference = provider.refund(
                    order, int(refund["amount_micro_cny"]), str(refund["refund_no"])
                )
            except FuiouRefundError as exc:
                if exc.reason != "unknown":
                    return _hold_for_review(conn, order, refund, exc, ts)
                # A timeout may hide a successful submission. Only poll this
                # reference from now on, including after a process restart.
                pending_ref = str(refund["refund_no"])
            except RefundPending as pending:
                pending_ref = pending.receipt
            if pending_ref is not None:
                conn.execute(
                    "UPDATE credit_refunds SET status='processing',payout_ref=? WHERE id=?",
                    (pending_ref, refund_id),
                )
                return {"id": refund_id, "status": "processing", "payout_ref": pending_ref}
        if not recorded:
            conn.execute(
                """INSERT INTO payment_transactions(order_id,provider,provider_txn_id,kind,amount_minor,currency,status,channel_status,created_at,updated_at)
                            VALUES(?,?,?,'refund',?,'CNY','paid','paid',?,?)""",
                (order["id"], order["method"], reference, refund["amount_micro_cny"], ts, ts),
            )
        conn.execute(
            "UPDATE credit_refunds SET status='paid',payout_ref=?,paid_at=? WHERE id=?",
            (reference, ts, refund_id),
        )
        conn.execute(
            "INSERT INTO audit_log(ts,actor,action,target,payload) VALUES(?,?,'credits.refund.original',?,?)",
            (ts, str(actor_id), refund["refund_no"], json.dumps({"payout_ref": reference})),
        )
        return {"id": refund_id, "status": "paid", "payout_ref": reference}


def channel_reconciliation(db: DatabasePool, day: str, code: str) -> dict[str, Any]:
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    start = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=ZoneInfo("Asia/Shanghai"))
    with db.connect() as conn:
        saved = conn.execute(
            "SELECT result_json FROM billing_channel_reports WHERE day=? AND provider=?",
            (day, code),
        ).fetchone()
        if saved:
            return dict(json.loads(saved["result_json"]))
        if code not in MOCK_CHANNELS:
            return {"day": day, "provider": code, "source": "awaiting_statement", "differences": []}
        rows = conn.execute(
            """SELECT o.order_no,t.provider_txn_id,t.kind,t.amount_minor,t.status,t.channel_status FROM payment_transactions t
                JOIN recharge_orders o ON o.id=t.order_id WHERE t.provider=? AND t.updated_at>=? AND t.updated_at<? ORDER BY t.id""",
            (code, int(start.timestamp()), int((start + timedelta(days=1)).timestamp())),
        )
        ledger = 0
        channel = 0
        differences = []
        for row in rows:
            amount = int(row["amount_minor"]) * (1 if row["kind"] == "payment" else -1)
            booked = row["status"] == "paid"
            received = row["channel_status"] == "paid"
            ledger += amount * int(booked)
            channel += amount * int(received)
            if booked != received:
                differences.append(dict(row))
        return {
            "day": day,
            "provider": code,
            "ledger_micro_cny": ledger,
            "channel_micro_cny": channel,
            "differences": differences,
        }


def sweep_refunds(
    db: DatabasePool, secret_repo: Any | None = None, *, fuiou_config: FuiouSettings = None
) -> int:
    with db.connect() as conn:
        pending = conn.execute("""SELECT r.id,r.approved_by,r.requested_by FROM credit_refunds r JOIN recharge_orders o ON o.id=r.order_id
                WHERE o.channel='online' AND r.payout_method='original' AND r.status IN ('approved','processing')
                  AND NOT EXISTS (SELECT 1 FROM payment_transactions t
                    WHERE t.provider=o.method AND t.provider_txn_id=r.refund_no AND t.kind='refund'
                      AND t.status='review')
                ORDER BY r.id LIMIT 100""").fetchall()
    settled = 0
    for row in pending:
        try:
            result = pay_original_refund(
                db,
                row["id"],
                row["approved_by"] or row["requested_by"],
                secret_repo=secret_repo,
                fuiou_config=fuiou_config,
            )
        except (MossworkError, httpx.HTTPError):
            logger.exception("Refund confirmation deferred for id=%s", row["id"])
            continue
        settled += int(result["status"] == "paid")
    return settled


def import_statement(
    db: DatabasePool, *, day: str, provider: str, statement: str, actor: int
) -> dict[str, Any]:
    """Match a settlement CSV against local posted transactions by reference and type."""
    import csv
    import io
    from datetime import datetime, timedelta
    from decimal import DecimalException
    from zoneinfo import ZoneInfo

    from octop.infra.credits.billing import cny_to_micro

    start = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=ZoneInfo("Asia/Shanghai"))
    source = csv.DictReader(io.StringIO(statement.lstrip("\ufeff")))
    required = {"provider_txn_id", "kind", "amount_cny", "currency"}
    if not required.issubset(source.fieldnames or []):
        raise MossworkError(
            ErrorCode.RECHARGE_STATE_INVALID,
            "missing statement columns",
            status=422,
            details={
                "billing_issue": "statement_columns",
                "columns": ", ".join(sorted(required.difference(source.fieldnames or []))),
            },
        )
    received: dict[tuple[str, str], int] = {}
    for idx, line in enumerate(source, 2):
        key = (line["provider_txn_id"], line["kind"])
        try:
            amount = cny_to_micro(line["amount_cny"])
            if (
                not key[0]
                or key[1] not in ("payment", "refund")
                or line["currency"] != "CNY"
                or key in received
                or not 0 < amount < 2**63
                or amount % 10000
            ):
                raise ValueError
        except (ValueError, DecimalException, TypeError) as error:
            raise MossworkError(
                ErrorCode.RECHARGE_STATE_INVALID,
                "invalid channel statement",
                status=422,
                details={"line": idx, "billing_issue": "statement_row"},
            ) from error
        received[key] = amount
    ts = now_ts()
    with db.transaction() as conn:
        transactions = conn.execute(
            """SELECT provider_txn_id,kind,amount_minor FROM payment_transactions
                         WHERE provider=? AND status='paid' AND updated_at>=? AND updated_at<?""",
            (provider, int(start.timestamp()), int((start + timedelta(days=1)).timestamp())),
        )
        booked = {
            (row["provider_txn_id"], row["kind"]): int(row["amount_minor"]) for row in transactions
        }
        diffs: list[dict[str, Any]] = [
            {
                "provider_txn_id": k[0],
                "kind": k[1],
                "ledger_micro_cny": booked.get(k),
                "channel_micro_cny": received.get(k),
            }
            for k in sorted(booked.keys() | received.keys())
            if booked.get(k) != received.get(k)
        ]
        result = {
            "day": day,
            "provider": provider,
            "source": "statement",
            "entries": len(received),
            "ledger_micro_cny": sum(v if k[1] == "payment" else -v for k, v in booked.items()),
            "channel_micro_cny": sum(v if k[1] == "payment" else -v for k, v in received.items()),
            "differences": diffs,
        }
        conn.execute(
            """INSERT INTO billing_channel_reports(day,provider,source_hash,result_json,imported_by,imported_at)
                 VALUES(?,?,?,?,?,?) ON CONFLICT(day,provider) DO UPDATE SET source_hash=excluded.source_hash,
                 result_json=excluded.result_json,imported_by=excluded.imported_by,imported_at=excluded.imported_at""",
            (
                day,
                provider,
                hashlib.sha256(statement.encode()).hexdigest(),
                json.dumps(result),
                actor,
                ts,
            ),
        )
        for diff in diffs:
            code = f"channel/{provider}/{day}/{diff['kind']}/{diff['provider_txn_id']}"
            conn.execute(
                """INSERT INTO billing_alerts(event_key,kind,amount_micro_cny,created_at) VALUES(?,'channel_difference',?,?)
                           ON CONFLICT(event_key) DO UPDATE SET amount_micro_cny=excluded.amount_micro_cny,resolved_at=NULL,resolved_by=NULL""",
                (code, (diff["ledger_micro_cny"] or 0) - (diff["channel_micro_cny"] or 0), ts),
            )
    return result
