"""Shared stream leases and per-operation payments for company services."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from typing import Any
from uuid import uuid4

from anyio import CancelScope

from octop.infra.credits import billing
from octop.infra.credits.guards import is_external_event_user, max_concurrent_streams
from octop.infra.db.pool import DatabasePool
from octop.infra.db.repos._base import now_ts
from octop.infra.errors import ErrorCode, MossworkError
from octop.infra.utils.asyncio import offload

LEASE_SECONDS = 60
logger = logging.getLogger(__name__)


def acquire_stream(db: DatabasePool, user_id: int, *, now: int | None = None) -> str:
    ts = now_ts() if now is None else now
    with db.transaction() as conn:
        billing.lock_wallet(conn, user_id)
        conn.execute(
            "DELETE FROM credit_stream_leases WHERE user_id=? AND expires_at<=?", (user_id, ts)
        )
        count = conn.execute(
            "SELECT COUNT(*) AS n FROM credit_stream_leases WHERE user_id=?", (user_id,)
        ).fetchone()
        limit = max_concurrent_streams()
        if int(count["n"]) >= limit:
            raise MossworkError(
                ErrorCode.CREDIT_STREAM_LIMIT,
                "too many concurrent streams",
                status=429,
                details={"limit": limit},
            )
        lease = uuid4().hex
        conn.execute(
            "INSERT INTO credit_stream_leases(lease_id,user_id,expires_at) VALUES (?,?,?)",
            (lease, user_id, ts + LEASE_SECONDS),
        )
        return lease


def release_stream(db: DatabasePool, lease: str) -> None:
    with db.transaction() as conn:
        conn.execute("DELETE FROM credit_stream_leases WHERE lease_id=?", (lease,))


def _renew(db: DatabasePool, lease: str) -> bool:
    ts = now_ts()
    with db.transaction() as conn:
        return bool(
            conn.execute(
                "UPDATE credit_stream_leases SET expires_at=? WHERE lease_id=? AND expires_at>?",
                (ts + LEASE_SECONDS, lease, ts),
            ).rowcount
            == 1
        )


@asynccontextmanager
async def _keep_alive(renew: Callable[[], bool]) -> AsyncIterator[None]:
    owner = asyncio.current_task()

    async def heartbeat() -> None:
        try:
            while True:
                await asyncio.sleep(LEASE_SECONDS / 3)
                if not await offload(renew):
                    break
        except Exception:
            logger.exception("Credit reservation heartbeat failed")
        if owner:
            owner.cancel()

    renewal = asyncio.create_task(heartbeat())
    try:
        yield
    finally:
        renewal.cancel()
        with CancelScope(shield=True):
            with suppress(asyncio.CancelledError):
                await renewal


@asynccontextmanager
async def billed_stream(
    db: DatabasePool,
    user_id: int,
    ref: str | None,
    *,
    prompt_tokens: int = 0,
    max_output_tokens: int = 1024,
    turn_key: str | None = None,
) -> AsyncIterator[int | None]:
    from octop.infra.credits.guards import begin_billed_stream
    from octop.infra.credits.holds import release_hold

    with CancelScope(shield=True):
        hold = await offload(
            begin_billed_stream,
            db,
            user_id,
            ref,
            turn_key,
            prompt_tokens=prompt_tokens,
            max_output_tokens=max_output_tokens,
        )
    if hold is None:
        yield None
        return

    def renew_hold() -> bool:
        from octop.infra.credits.policy import hold_ttl_seconds

        ts = now_ts()
        with db.transaction() as conn:
            renewed = conn.execute(
                "UPDATE credit_holds SET expires_at=? WHERE id=? AND status='held' AND expires_at>?",
                (ts + hold_ttl_seconds(conn), hold, ts),
            )
            if renewed.rowcount:
                return True
            row = conn.execute("SELECT status FROM credit_holds WHERE id=?", (hold,)).fetchone()
            return bool(row and row["status"] in ("settled", "settlement_failed"))

    try:
        async with _keep_alive(renew_hold):
            yield hold
    finally:
        if hold is not None:
            with CancelScope(shield=True):
                await offload(release_hold, db, hold)


async def billable_text_reply(
    services: Any,
    user_id: int,
    agent_id: str,
    model_ref: str,
    llm: Any,
    messages: list[Any],
    *,
    source: str,
) -> str:
    """Request provider usage for standalone chat actions that bypass the agent graph."""
    from langchain_core.messages import message_chunk_to_message

    from octop.infra.credits.holds import mark_settlement_failed, settle_hold
    from octop.infra.gateway.process.usage_record import turn_usage_from_messages
    from octop.infra.utils.llm_text import ainvoke_text, llm_text_content

    prompt_tokens = max(1, sum(len(str(getattr(m, "content", m))) for m in messages) // 4)
    async with billed_stream(
        services.db, user_id, model_ref, prompt_tokens=prompt_tokens
    ) as hold_id:
        if hold_id is None:
            return await ainvoke_text(llm, messages)
        async with asyncio.timeout(30):
            chunks = llm.astream(messages)
            reply = await anext(chunks)
            async for chunk in chunks:
                reply += chunk
        response = message_chunk_to_message(reply)
        usage = turn_usage_from_messages([response])
        if not usage or not usage["total_tokens"]:
            raise MossworkError(ErrorCode.INTERNAL_ERROR, "model returned no usage for billing")
        with CancelScope(shield=True):
            try:
                usage_id = await offload(
                    services.usage_repo.record,
                    agent_id=agent_id,
                    user_id=user_id,
                    thread_id="",
                    source=source,
                    model=model_ref,
                    gateway_call_id=response.id,
                    credit_hold_id=hold_id,
                    input_tokens=usage["input_tokens"],
                    output_tokens=usage["output_tokens"],
                    uncached_input_tokens=usage["uncached_input_tokens"],
                    cache_read_tokens=usage["cache_read_tokens"],
                    cache_write_tokens=usage["cache_write_tokens"],
                    reasoning_tokens=usage["reasoning_tokens"],
                )
                # A replay returns the prior usage id without linking this hold.
                await offload(settle_hold, services.db, hold_id, usage, usage_id, require_link=True)
            except Exception as exc:
                await offload(
                    mark_settlement_failed, services.db, hold_id, usage=usage, error=str(exc)
                )
                raise
        return llm_text_content(response)


def uses_plugin_wallet(db: DatabasePool, user_id: int) -> bool:
    with db.connect() as conn:
        return is_external_event_user(conn, user_id) or billing.credit_billing_enabled(
            conn, user_id
        )


def _reserve(
    db: DatabasePool, user: int, plugin: str, key: str, digest: str, duration: int | None = None
) -> tuple[str | None, dict[str, Any] | None]:
    from octop.infra.credits.holds import assert_video_units

    ts = now_ts()
    with db.transaction() as conn:
        if not is_external_event_user(conn, user):
            return None, None
        units = assert_video_units(duration) if plugin == "video" else 1
        billing.lock_wallet(conn, user)
        billing.expire_due_grants(conn, user, ts)
        old = conn.execute(
            "SELECT * FROM credit_plugin_operations WHERE user_id=? AND operation_key=?",
            (user, key),
        ).fetchone()
        if old:
            if old["request_hash"] != digest or old["plugin"] != plugin:
                raise MossworkError(ErrorCode.FORBIDDEN, "operation key conflict", status=409)
            if old["status"] == "completed":
                return None, json.loads(old["result_json"])
            if old["status"] == "reserved":
                raise MossworkError(ErrorCode.FORBIDDEN, "operation in progress", status=409)
            if old["status"] == "abandoned":
                raise MossworkError(
                    ErrorCode.FORBIDDEN,
                    "provider result unknown",
                    status=409,
                    details={"reason": "operation_result_unknown"},
                )
        price = billing.lookup_pricing(conn, "plugin:" + plugin, ts)
        if price is None or billing.plugin_unit_micro(price) <= 0:
            raise MossworkError(
                ErrorCode.FORBIDDEN,
                "plugin disabled",
                details={"reason": "plugin_disabled", "plugin": plugin},
            )
        amount = billing.plugin_unit_micro(price) * units
        balance, status, _, _ = billing.spendable_micro(conn, user, ts)
        if status != "active":
            raise MossworkError(ErrorCode.CREDIT_ACCOUNT_FROZEN, "credit account frozen")
        if balance < amount:
            raise MossworkError(ErrorCode.CREDIT_EXHAUSTED, "insufficient credit")
        from octop.infra.credits.holds import _check_caps
        from octop.infra.credits.operations import check_model_budget

        estimate = price.cost_unit_price_micro_cny
        estimate = None if estimate is None else estimate * units
        check_model_budget(conn, db.dialect, "plugin:" + plugin, ts, estimate)
        _check_caps(conn, user, ts, amount)
        grants = billing.available_grants(conn, user, ts)
        if sum(row["available_micro_cny"] for row in grants) < max(
            amount, billing.min_balance_micro()
        ):
            raise MossworkError(ErrorCode.CREDIT_EXHAUSTED, "insufficient credit")
        guard = uuid4().hex
        conn.execute(
            """INSERT INTO credit_plugin_operations
            (user_id,operation_key,guard_token,plugin,request_hash,status,pricing_id,amount_micro_cny,created_at,expires_at,pricing_snapshot,estimated_cost_micro_cny)
            VALUES (?,?,?,?,?,'reserved',?,?,?,?,?,?) ON CONFLICT(user_id,operation_key) DO UPDATE SET
            guard_token=excluded.guard_token,status='reserved',pricing_id=excluded.pricing_id,
            amount_micro_cny=excluded.amount_micro_cny,created_at=excluded.created_at,expires_at=excluded.expires_at,
            pricing_snapshot=excluded.pricing_snapshot,estimated_cost_micro_cny=excluded.estimated_cost_micro_cny""",
            (
                user,
                key,
                guard,
                plugin,
                digest,
                price.id,
                amount,
                ts,
                ts + LEASE_SECONDS,
                price.snapshot(),
                estimate,
            ),
        )
        if old:
            conn.execute(
                "DELETE FROM credit_plugin_allocations WHERE user_id=? AND operation_key=?",
                (user, key),
            )
        remaining = amount
        for row in grants:
            piece = min(remaining, int(row["available_micro_cny"]))
            if piece:
                conn.execute(
                    "INSERT INTO credit_plugin_allocations(user_id,operation_key,grant_id,amount_micro_cny) VALUES (?,?,?,?)",
                    (user, key, row["id"], piece),
                )
                remaining -= piece
            if not remaining:
                break
        return guard, None


def _renew_payment(db: DatabasePool, user: int, key: str, guard: str) -> bool:
    ts = now_ts()
    with db.transaction() as conn:
        return bool(
            conn.execute(
                """UPDATE credit_plugin_operations SET expires_at=? WHERE
            user_id=? AND operation_key=? AND guard_token=? AND status='reserved' AND expires_at>?""",
                (ts + LEASE_SECONDS, user, key, guard, ts),
            ).rowcount
            == 1
        )


def _finish(
    db: DatabasePool, user: int, key: str, guard: str, result: dict[str, Any] | None
) -> None:
    ts = now_ts()
    with db.transaction() as conn:
        billing.lock_wallet(conn, user)
        op = conn.execute(
            "SELECT * FROM credit_plugin_operations WHERE user_id=? AND operation_key=? AND guard_token=? AND status='reserved'",
            (user, key, guard),
        ).fetchone()
        if op is None:
            if result is not None:
                raise MossworkError(
                    ErrorCode.FORBIDDEN,
                    "provider result unknown",
                    status=409,
                    details={"reason": "operation_result_unknown"},
                )
            return
        conn.execute(
            "UPDATE credit_plugin_operations SET status=?, result_json=? WHERE user_id=? AND operation_key=?",
            (
                "completed" if result is not None else "released",
                json.dumps(result) if result is not None else None,
                user,
                key,
            ),
        )
        if result is not None:
            rows = conn.execute(
                """SELECT a.amount_micro_cny,g.id,g.campaign_id,g.bucket FROM credit_plugin_allocations a JOIN credit_grants g ON g.id=a.grant_id
                                WHERE a.user_id=? AND a.operation_key=? ORDER BY g.expires_at,g.id""",
                (user, key),
            ).fetchall()
            pricing = conn.execute(
                "SELECT * FROM model_pricing WHERE id=?", (op["pricing_id"],)
            ).fetchone()
            frozen = (
                billing.ModelPricingRow.from_snapshot(op["pricing_snapshot"])
                if op["pricing_snapshot"]
                else billing.ModelPricingRow.from_row(pricing)
            )
            unit = billing.plugin_unit_micro(frozen)
            actual = (
                unit * max(0, int(result.get("duration", int(op["amount_micro_cny"]) // unit)))
                if op["plugin"] == "video"
                else int(op["amount_micro_cny"])
            )
            meta = {
                "operation_key": key,
                "plugin": op["plugin"],
                "per_call": op["plugin"] != "video",
                **billing.usage_snapshot(frozen, {"units": actual // unit}),
            }
            basis = (
                None
                if frozen.cost_unit_price_micro_cny is None
                else frozen.cost_unit_price_micro_cny * (actual // unit)
            )
            for row in rows:
                amount = min(actual, int(row["amount_micro_cny"]))
                if not amount:
                    break
                actual -= amount
                conn.execute(
                    "UPDATE credit_grants SET remaining_micro_cny=remaining_micro_cny-? WHERE id=?",
                    (amount, row["id"]),
                )
                billing._insert_ledger(
                    conn,
                    user_id=user,
                    grant_id=row["id"],
                    campaign_id=row["campaign_id"],
                    usage_log_id=None,
                    kind="consume",
                    delta=-amount,
                    balance_after=billing._active_remaining(conn, user),
                    bucket=row["bucket"],
                    model_ref="plugin:" + op["plugin"],
                    pricing_id=op["pricing_id"],
                    meta=meta,
                    cost_micro_cny=basis if actual == 0 else None,
                    now=ts,
                )
            if actual:
                billing.fefo_debit(
                    conn,
                    user_id=user,
                    amount=actual,
                    kind="consume",
                    now=ts,
                    model_ref="plugin:" + op["plugin"],
                    pricing_id=op["pricing_id"],
                    meta=meta,
                    cost_micro_cny=basis,
                    allow_partial=True,
                    dialect=db.dialect,
                )
        billing.expire_due_grants(conn, user, ts)


async def paid_company_call(
    db: DatabasePool,
    user: int,
    task: str,
    action: str,
    plugin: str,
    body: dict[str, Any],
    invoke: Callable[[], Awaitable[dict[str, Any]]],
) -> dict[str, Any]:
    digest = hashlib.sha256(
        json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    # Older desktop versions omitted operation IDs for search and transcription.
    key = f"{task}/{action}/{body.get('operation_id') or digest}"
    with CancelScope(shield=True):
        guard, cached = await offload(_reserve, db, user, plugin, key, digest, body.get("duration"))
    if cached is not None:
        return cached
    if guard is None:
        return await invoke()
    try:
        async with _keep_alive(lambda: _renew_payment(db, user, key, guard)):
            result = await invoke()
    except BaseException:
        with CancelScope(shield=True):
            await offload(_finish, db, user, key, guard, None)
        raise
    with CancelScope(shield=True):
        await offload(_finish, db, user, key, guard, result)
    return result
