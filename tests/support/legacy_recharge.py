"""Seed a pending checkout created by a previous wallet version."""

from __future__ import annotations

from typing import Any

from octop.infra.credits.recharge import RechargeService
from octop.infra.db.pool import DatabasePool
from octop.infra.db.repos._base import now_ts


def legacy_mock_order(
    db: DatabasePool,
    *,
    user_id: int,
    amount_micro: int,
    provider: str,
    idempotency_key: str,
    now: int | None = None,
) -> dict[str, Any]:
    ts = now if now is not None else now_ts()
    row = RechargeService(db)._pending_online(
        user_id=user_id,
        amount_micro=amount_micro,
        provider=provider,
        idempotency_key=idempotency_key,
        ts=ts,
    )
    with db.transaction() as conn:
        conn.execute(
            """INSERT INTO payment_transactions(order_id,provider,provider_txn_id,kind,
                            amount_minor,currency,status,created_at,updated_at)
                        VALUES(?,?,?,'payment',?,'CNY','pending',?,?) ON CONFLICT DO NOTHING""",
            (row["id"], provider, "mock-" + row["order_no"], amount_micro, ts, ts),
        )
    return row
