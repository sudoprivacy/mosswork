"""Operator wallet, recharge, refund, card, and pricing surfaces."""

from __future__ import annotations

import json
from typing import Any, Literal

from fastapi import APIRouter, Depends, Header, Query
from fastapi.responses import Response as RawResponse
from pydantic import BaseModel, Field

from octop.api.common.billing_inputs import BillingDay, BillingMonth, CnyAmount
from octop.api.deps import get_server, require_permission
from octop.infra.credits import admin_views
from octop.infra.credits.billing import format_cny, list_pricing, lookup_pricing
from octop.infra.credits.cards import CardService, card_revenue_summary, load_card_pepper
from octop.infra.credits.recharge import RechargeService
from octop.infra.db.repos._base import now_ts
from octop.infra.db.repos.credit_usage import is_external_event_user
from octop.infra.errors import ErrorCode, MossworkError
from octop.infra.users.identity import User
from octop.infra.users.permissions import user_has_permission

router = APIRouter()


def _pepper(server: Any) -> bytes:
    return load_card_pepper(server.services.secret_repo)


def _cards(server: Any) -> CardService:
    return CardService(server.services.db, pepper=_pepper(server))


def _recharge(server: Any) -> RechargeService:
    return RechargeService(
        server.services.db, server.services.secret_repo, config=server.services.config
    )


class FreezeBody(BaseModel):
    reason: str = Field(default="", max_length=500)


class OfflineOrderBody(BaseModel):
    user_id: int
    principal_cny: CnyAmount
    paid_cny: CnyAmount
    method: str
    payment_ref: str
    payer_name: str
    proof_file_ids: list[str] = Field(min_length=1)
    bonus_cny: CnyAmount = "0"
    bonus_valid_days: int = Field(default=365, gt=0)
    note: str = ""
    idempotency_key: str


class RefundBody(BaseModel):
    amount_cny: CnyAmount
    reason: str = Field(min_length=5)
    idempotency_key: str
    payout_method: Literal["offline", "original"] = "offline"
    identity_verified: bool = False
    payee_name: str = ""


class CardPartner(BaseModel):
    id: int
    name: str
    discount_ppm: int = Field(description="Sale price relative to face value in parts per million")


class CardPartnerList(BaseModel):
    items: list[CardPartner]


class CardBatchBody(BaseModel):
    partner_id: int | None = Field(
        default=None, gt=0, description="Active distributor ID, required only for partner sales"
    )
    face_value_cny: CnyAmount
    sale_price_cny: CnyAmount
    quantity: int = Field(ge=1, le=100000)
    brand_code: str = Field(min_length=4, max_length=4)
    sales_channel: str = "direct"
    redeem_window_days: int = 1095
    bonus_cny: CnyAmount = "0"


class StockOutBody(BaseModel):
    card_no_from: str
    card_no_to: str
    receiver: str = Field(min_length=1, pattern=r"\S")
    amount_received_cny: CnyAmount = "0"
    approver_id: int | None = None


def _micro(value: str) -> int:
    from octop.infra.credits.billing import cny_to_micro

    return cny_to_micro(value)


@router.get("/wallets", summary="Search wallets")
async def search_wallets(
    q: str = Query(min_length=1),
    _user: User = Depends(require_permission("billing.view")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    q = q.strip()
    if not q:
        return {"items": []}
    literal = q.replace("!", "!!").replace("%", "!%").replace("_", "!_")
    with server.services.db.connect() as conn:
        rows = conn.execute(
            """
            SELECT u.id, u.username, u.phone
            FROM users u
            WHERE (u.role='external_event_user' OR u.promo_registered=1)
              AND (LOWER(u.username) LIKE LOWER(?) ESCAPE '!'
               OR CAST(u.id AS TEXT) = ?
               OR u.phone = ?
               OR u.id IN (SELECT user_id FROM recharge_orders WHERE payment_ref = ? OR order_no = ?)
               OR u.id IN (SELECT claimed_by_user_id FROM promo_vouchers WHERE voucher_code = ? OR qr_token = ?))
            ORDER BY CASE WHEN u.username = ? THEN 0 WHEN LOWER(u.username) = LOWER(?) THEN 1
                          WHEN CAST(u.id AS TEXT) = ? OR u.phone = ? THEN 2 ELSE 3 END,
                     LOWER(u.username), u.id
            LIMIT 20
            """,
            (f"%{literal}%", q, q, q, q, q.upper(), q, q, q, q, q),
        ).fetchall()
    return {
        "items": [
            {
                "user_id": int(row["id"]),
                "username": str(row["username"]),
                "phone_masked": _mask(row["phone"]),
            }
            for row in rows
        ]
    }


def _mask(phone: Any) -> str | None:
    if phone is None:
        return None
    text = str(phone)
    if len(text) < 7:
        return text
    return f"{text[:3]}****{text[-4:]}"


@router.get("/wallets/{user_id}", summary="Wallet 360 view")
def wallet_detail(
    user_id: int,
    page: int = Query(default=1, ge=1),
    kind: str = "all",
    bucket: str | None = None,
    _user: User = Depends(require_permission("billing.view")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    profile = admin_views.wallet_profile(
        server.services.db, user_id, page=page, kind=kind, bucket=bucket
    )
    profile["recharge_orders"] = _recharge(server).list_user_orders(user_id)
    return profile


@router.post("/wallets/{user_id}/freeze", summary="Freeze a wallet")
async def freeze_wallet(
    user_id: int,
    body: FreezeBody,
    user: User = Depends(require_permission("billing.operate")),
    server: Any = Depends(get_server),
) -> dict[str, str]:
    _set_frozen(server, user_id, True, body.reason, user.id)
    return {"status": "frozen"}


@router.post("/wallets/{user_id}/unfreeze", summary="Unfreeze a wallet")
async def unfreeze_wallet(
    user_id: int,
    body: FreezeBody,
    user: User = Depends(require_permission("billing.operate")),
    server: Any = Depends(get_server),
) -> dict[str, str]:
    _set_frozen(server, user_id, False, body.reason, user.id)
    return {"status": "active"}


def _set_frozen(server: Any, user_id: int, frozen: bool, reason: str, actor_id: int) -> None:
    from octop.infra.credits.billing import lock_account

    text = reason.strip() or ("operator freeze" if frozen else "operator unfreeze")
    ts = now_ts()
    with server.services.db.transaction() as conn:
        lock_account(conn, user_id, ts, server.services.db.dialect)
        if frozen:
            conn.execute(
                """
                UPDATE credit_accounts
                SET status = 'frozen', frozen_reason = ?, frozen_at = ?, frozen_by = ?, updated_at = ?
                WHERE user_id = ?
                """,
                (text, ts, actor_id, ts, user_id),
            )
        else:
            conn.execute(
                """
                UPDATE credit_accounts
                SET status = 'active', frozen_reason = NULL, frozen_at = NULL, updated_at = ?
                WHERE user_id = ?
                """,
                (ts, user_id),
            )


@router.get("/recharge-orders", summary="List recharge orders")
def list_recharge_orders(
    q: str = "",
    status: str = "",
    channel: str = "",
    page: int = Query(default=1, ge=1),
    _user: User = Depends(require_permission("billing.view")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    rows = _recharge(server).list_orders(
        limit=51, offset=(page - 1) * 50, query=q, status=status, channel=channel
    )
    return {"items": rows[:50], "has_more": len(rows) > 50}


@router.get(
    "/recharge-orders/{order_id}/detail", summary="Recharge details and authorized receipts"
)
def recharge_detail(
    order_id: int,
    user: User = Depends(require_permission("billing.view")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    return admin_views.order_detail(
        server.services.db, order_id, show_receipts=user_has_permission(user, "billing.finance")
    )


@router.get("/payments/events", summary="Recent payment event outcomes without raw webhook data")
def payment_events(
    _user: User = Depends(require_permission("billing.finance")), server: Any = Depends(get_server)
) -> dict[str, Any]:
    return {"items": admin_views.payment_events(server.services.db)}


@router.get("/billing/model-budgets", summary="Daily model cost budgets")
def budgets(
    _user: User = Depends(require_permission("billing.pricing")), server: Any = Depends(get_server)
) -> dict[str, Any]:
    return {"items": admin_views.model_budgets(server.services.db)}


@router.get("/refunds", summary="List refund requests")
async def list_refunds(
    _user: User = Depends(require_permission("billing.view")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    return {"items": _recharge(server).list_refunds()}


@router.get("/approvals", summary="List pending billing reviews")
async def list_approvals(
    _user: User = Depends(require_permission("billing.approve")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    return {"items": _recharge(server).list_approvals()}


class ApprovalRejectBody(BaseModel):
    reason: str = Field(min_length=5, max_length=500)


@router.post("/approvals/{approval_id}/approve", summary="Approve a pending billing review")
async def approve_request(
    approval_id: int,
    user: User = Depends(require_permission("billing.approve")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    return _recharge(server).approve_request(approval_id, actor_id=user.id)


@router.post("/approvals/{approval_id}/reject", summary="Reject a pending billing review")
async def reject_request(
    approval_id: int,
    body: ApprovalRejectBody,
    user: User = Depends(require_permission("billing.approve")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    return _recharge(server).reject_request(approval_id, actor_id=user.id, reason=body.reason)


@router.post("/recharge-orders", summary="Create an offline recharge order")
def create_offline(
    body: OfflineOrderBody,
    user: User = Depends(require_permission("billing.operate")),
    server: Any = Depends(get_server),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> dict[str, Any]:
    with server.services.db.connect() as conn:
        if not is_external_event_user(conn, body.user_id):
            raise MossworkError(ErrorCode.FORBIDDEN, "event wallet required", status=403)
    return _recharge(server).create_offline(
        user_id=body.user_id,
        principal_micro=_micro(body.principal_cny),
        paid_micro=_micro(body.paid_cny),
        method=body.method,
        payment_ref=body.payment_ref,
        payer_name=body.payer_name,
        proof_file_ids=body.proof_file_ids,
        idempotency_key=idempotency_key or body.idempotency_key,
        actor_id=user.id,
        bonus_micro=_micro(body.bonus_cny),
        bonus_valid_days=body.bonus_valid_days,
        note=body.note,
    )


@router.post("/recharge-orders/{order_id}/confirm-paid", summary="Confirm an offline payment")
async def confirm_paid(
    order_id: int,
    user: User = Depends(require_permission("billing.finance")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    return _recharge(server).confirm_paid(order_id, actor_id=user.id)


@router.post("/recharge-orders/{order_id}/void", summary="Void an uncredited recharge order")
async def void_order(
    order_id: int,
    user: User = Depends(require_permission("billing.operate")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    return _recharge(server).void(order_id, actor_id=user.id)


@router.post(
    "/recharge-orders/{order_id}/refunds",
    summary="Request a refund",
    description="A different finance operator must approve the request before payout.",
)
async def create_refund(
    order_id: str,
    body: RefundBody,
    user: User = Depends(require_permission("billing.operate")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    service = _recharge(server)
    return service.request_refund(
        service.resolve_order_id(order_id),
        amount_micro=_micro(body.amount_cny),
        reason=body.reason,
        actor_id=user.id,
        idempotency_key=body.idempotency_key,
        payout_method=body.payout_method,
        identity_verified=body.identity_verified,
        payee_name=body.payee_name,
    )


@router.post("/refunds/{refund_id}/approve", summary="Approve a refund")
async def approve_refund(
    refund_id: int,
    user: User = Depends(require_permission("billing.finance")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    return _recharge(server).approve_refund(refund_id, actor_id=user.id)


@router.post("/refunds/{refund_id}/reject", summary="Reject a refund")
async def reject_refund(
    refund_id: int,
    user: User = Depends(require_permission("billing.finance")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    return _recharge(server).reject_refund(refund_id, actor_id=user.id)


class ReverseBody(BaseModel):
    reason: str = Field(min_length=5, max_length=500)


@router.post(
    "/recharge-orders/{order_id}/reverse", summary="Reverse a credited order without a payout"
)
async def reverse_order(
    order_id: str,
    body: ReverseBody,
    user: User = Depends(require_permission("billing.finance")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    service = _recharge(server)
    return service.reverse(service.resolve_order_id(order_id), actor_id=user.id, reason=body.reason)


@router.get("/finance/reconciliation", summary="Three-way wallet conservation")
async def finance_reconciliation(
    _user: User = Depends(require_permission("billing.finance")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    from octop.infra.credits.finance_reconcile import reconciliation_overview

    return reconciliation_overview(
        server.services.db, campaign_id=None, start=None, end=None, ledger_limit=20
    )


@router.get("/finance/reconciliation.xlsx", summary="Download the reconciliation workbook")
async def finance_reconciliation_xlsx(
    _user: User = Depends(require_permission("billing.finance")),
    server: Any = Depends(get_server),
) -> RawResponse:
    from octop.infra.credits.finance_reconcile import (
        build_reconciliation_xlsx,
        reconciliation_filename,
    )

    content = build_reconciliation_xlsx(server.services.db, campaign_id=None, start=None, end=None)
    filename = reconciliation_filename(None, "export")
    return RawResponse(
        content,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/finance/reconciliation.csv", summary="Download the three-way reconciliation CSV")
async def finance_reconciliation_csv(
    _user: User = Depends(require_permission("billing.finance")),
    server: Any = Depends(get_server),
) -> RawResponse:
    from octop.infra.credits.finance_reconcile import reconciliation_csv

    return RawResponse(
        reconciliation_csv(server.services.db),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="reconciliation.csv"'},
    )


class PaidBody(BaseModel):
    payout_ref: str = Field(min_length=1)


@router.post("/refunds/{refund_id}/mark-paid", summary="Record a refund payout")
async def mark_paid(
    refund_id: int,
    body: PaidBody,
    user: User = Depends(require_permission("billing.finance")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    return _recharge(server).mark_refund_paid(
        refund_id, payout_ref=body.payout_ref, actor_id=user.id
    )


class WriteoffBody(BaseModel):
    amount_cny: CnyAmount
    reason: str = Field(min_length=5)


@router.post("/wallets/{user_id}/debt/writeoff", summary="Write off debt")
async def writeoff(
    user_id: int,
    body: WriteoffBody,
    user: User = Depends(require_permission("billing.finance")),
    server: Any = Depends(get_server),
) -> dict[str, int]:
    from octop.infra.credits.operations import request_wallet_review

    review = request_wallet_review(
        server.services.db,
        kind="writeoff",
        user_id=user_id,
        actor_id=user.id,
        payload={"amount_micro": _micro(body.amount_cny), "reason": body.reason},
    )
    if review is not None:
        raise MossworkError(
            ErrorCode.APPROVAL_REQUIRED,
            "second approver required",
            status=202,
            details={"approval_id": review},
        )
    return _recharge(server).writeoff(
        user_id, amount_micro=_micro(body.amount_cny), reason=body.reason, actor_id=user.id
    )


@router.get(
    "/card-batches/partners",
    summary="List active distributors for prepaid card issuance",
    description="Requires billing.cards. Returns only the ID, name and sale rate for each distributor.",
)
def card_partners(
    _user: User = Depends(require_permission("billing.cards")),
    server: Any = Depends(get_server),
) -> CardPartnerList:
    rows = admin_views.active_card_partners(server.services.db)
    return CardPartnerList(items=[CardPartner(**row) for row in rows])


@router.post("/card-batches", summary="Create a prepaid card batch")
async def create_cards(
    body: CardBatchBody,
    user: User = Depends(require_permission("billing.cards")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    return _cards(server).create_batch(
        face_value_micro=_micro(body.face_value_cny),
        sale_price_micro=_micro(body.sale_price_cny),
        quantity=body.quantity,
        brand_code=body.brand_code,
        sales_channel=body.sales_channel,
        partner_id=body.partner_id,
        actor_id=user.id,
        redeem_window_days=body.redeem_window_days,
        bonus_micro=_micro(body.bonus_cny),
    )


@router.post(
    "/card-batches/{batch_id}/export",
    summary="Export a sealed card package",
    description="Returns an encrypted ZIP containing cards.xlsx. Card numbers and PINs are "
    "text cells. Only the first export contains PINs.",
)
def export_cards(
    batch_id: int,
    user: User = Depends(require_permission("billing.cards")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    return _cards(server).export_batch(batch_id, actor_id=user.id)


@router.post("/card-batches/{batch_id}/stock-out", summary="Activate a card number range")
async def stock_out(
    batch_id: int,
    body: StockOutBody,
    user: User = Depends(require_permission("billing.cards")),
    server: Any = Depends(get_server),
) -> dict[str, int]:
    return _cards(server).stock_out(
        batch_id,
        card_no_from=body.card_no_from,
        card_no_to=body.card_no_to,
        receiver=body.receiver,
        amount_received_micro=_micro(body.amount_received_cny),
        actor_id=user.id,
        approver_id=body.approver_id,
    )


@router.post("/cards/{card_no}/freeze", summary="Freeze a prepaid card")
async def freeze_card(
    card_no: str,
    user: User = Depends(require_permission("billing.operate")),
    server: Any = Depends(get_server),
) -> dict[str, str]:
    return _cards(server).set_status(card_no, "frozen", actor_id=user.id)


@router.post("/cards/{card_no}/unfreeze", summary="Unfreeze a prepaid card")
async def unfreeze_card(
    card_no: str,
    user: User = Depends(require_permission("billing.operate")),
    server: Any = Depends(get_server),
) -> dict[str, str]:
    return _cards(server).set_status(card_no, "active", actor_id=user.id)


class CardReturnBody(BaseModel):
    identity_verified: bool
    payee_name: str = Field(min_length=1, max_length=80)
    payout_method: str = "offline"


@router.post("/cards/{card_no}/loss", summary="Report a named prepaid card lost")
async def report_card_loss(
    card_no: str,
    user: User = Depends(require_permission("billing.operate")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    return _cards(server).report_loss(card_no, actor_id=user.id)


@router.post("/cards/{card_no}/return", summary="Register a prepaid card return")
async def return_card(
    card_no: str,
    body: CardReturnBody,
    user: User = Depends(require_permission("billing.operate")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    return _cards(server).register_return(
        card_no=card_no,
        actor_id=user.id,
        identity_verified=body.identity_verified,
        payee_name=body.payee_name,
        payout_method=body.payout_method,
    )


@router.post("/cards/{card_no}/void", summary="Void a prepaid card")
async def void_card(
    card_no: str,
    user: User = Depends(require_permission("billing.operate")),
    server: Any = Depends(get_server),
) -> dict[str, str]:
    return _cards(server).set_status(card_no, "voided", actor_id=user.id)


@router.post("/cards/{card_no}/replace", summary="Replace an expired or frozen card")
async def replace_card(
    card_no: str,
    user: User = Depends(require_permission("billing.operate")),
    server: Any = Depends(get_server),
) -> dict[str, str]:
    return _cards(server).replace_card(card_no, actor_id=user.id)


@router.get("/cards", summary="Look up prepaid cards without revealing PINs")
async def list_cards(
    q: str = Query(default=""),
    _user: User = Depends(require_permission("billing.view")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    with server.services.db.connect() as conn:
        if q.strip():
            rows = conn.execute(
                """
                SELECT c.card_no, c.status, c.batch_id, c.redeemed_by_user_id, c.redeem_deadline, u.username
                FROM prepaid_cards c LEFT JOIN users u ON u.id = c.redeemed_by_user_id
                WHERE c.card_no = ? OR CAST(c.batch_id AS TEXT) = ? OR CAST(c.redeemed_by_user_id AS TEXT) = ? OR LOWER(u.username)=LOWER(?)
                ORDER BY c.id DESC
                LIMIT 50
                """,
                (q, q, q, q),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT c.card_no, c.status, c.batch_id, c.redeemed_by_user_id, c.redeem_deadline, u.username
                FROM prepaid_cards c LEFT JOIN users u ON u.id = c.redeemed_by_user_id
                ORDER BY c.id DESC
                LIMIT 50
                """
            ).fetchall()
    return {
        "items": [
            {
                "card_no": str(row["card_no"]),
                "redeem_deadline": row["redeem_deadline"],
                "status": str(row["status"]),
                "batch_id": int(row["batch_id"]),
                "redeemed_by_user_id": row["redeemed_by_user_id"],
                "redeemed_by_username": row["username"],
            }
            for row in rows
        ]
    }


@router.get("/finance/unsettled-usage", summary="List holds waiting for settlement")
async def unsettled(
    _user: User = Depends(require_permission("billing.finance")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    with server.services.db.connect() as conn:
        rows = conn.execute(
            """
            SELECT h.id, h.user_id, u.username, h.model_ref, h.amount_micro_cny, h.status,
                   h.retry_count, h.last_error, h.usage_log_id
            FROM credit_holds h LEFT JOIN users u ON u.id = h.user_id
            WHERE h.status = 'settlement_failed'
            ORDER BY h.created_at ASC
            LIMIT 200
            """
        ).fetchall()
    return {
        "items": [
            {
                "id": int(row["id"]),
                "user_id": int(row["user_id"]),
                "username": row["username"],
                "model_ref": str(row["model_ref"]),
                "amount_cny": format_cny(int(row["amount_micro_cny"])),
                "status": str(row["status"]),
                "retry_count": int(row["retry_count"]),
                "last_error": row["last_error"],
                "usage_log_id": row["usage_log_id"],
            }
            for row in rows
        ]
    }


class RetryBody(BaseModel):
    hold_ids: list[int] = Field(default_factory=list, max_length=200)
    usage: dict[str, int] | None = None


class HoldWriteoffBody(BaseModel):
    reason: str = Field(min_length=5, max_length=500)


@router.post("/finance/unsettled-usage/retry", summary="Retry failed hold settlement")
def retry_unsettled(
    body: RetryBody,
    _user: User = Depends(require_permission("billing.finance")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    from octop.infra.credits.holds import retry_failed_holds

    done = retry_failed_holds(
        server.services.db, hold_ids=body.hold_ids, fallback_usage=body.usage
    )
    return {"retried": done}


@router.post("/finance/holds/{hold_id}/writeoff", summary="Write off a hold that has no usage")
async def writeoff_hold_route(
    hold_id: int,
    body: HoldWriteoffBody,
    user: User = Depends(require_permission("billing.finance")),
    server: Any = Depends(get_server),
) -> dict[str, int]:
    from octop.infra.credits.holds import writeoff_hold

    return writeoff_hold(server.services.db, hold_id, reason=body.reason, actor=user.username)


@router.get("/pricing/{model_ref:path}/versions", summary="Price version history")
async def pricing_versions(
    model_ref: str,
    _user: User = Depends(require_permission("billing.pricing")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    items = [item for item in list_pricing(server.services.db) if item["model_ref"] == model_ref]
    with server.services.db.connect() as conn:
        current = lookup_pricing(conn, model_ref, now_ts())
    return {"items": items, "current_id": None if current is None else current.id}


@router.get("/finance/summary", summary="Live finance totals for a month")
async def finance_summary(
    month: BillingMonth,
    _user: User = Depends(require_permission("billing.finance")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    from octop.infra.credits.recharge import shanghai_month_bounds

    start, end = shanghai_month_bounds(month)
    with server.services.db.connect() as conn:
        paid = conn.execute(
            """
            SELECT COALESCE(SUM(remaining_micro_cny), 0) AS total
            FROM credit_grants
            WHERE bucket = 'paid' AND expired_at IS NULL
            """
        ).fetchone()
        debt = conn.execute(
            "SELECT COALESCE(SUM(debt_micro_cny), 0) AS total FROM credit_accounts"
        ).fetchone()
        recharged = conn.execute(
            """
            SELECT COALESCE(SUM(principal_micro_cny), 0) AS total
            FROM recharge_orders
            WHERE status IN ('credited', 'refunding', 'partially_refunded', 'refunded')
              AND credited_at >= ? AND credited_at < ?
            """,
            (start, end),
        ).fetchone()
        consumed = conn.execute(
            """
            SELECT COALESCE(SUM(-delta_micro_cny), 0) AS total
            FROM credit_ledger
            WHERE kind = 'consume' AND delta_micro_cny < 0 AND created_at >= ? AND created_at < ?
            """,
            (start, end),
        ).fetchone()
    cards = card_revenue_summary(server.services.db)
    return {
        "month": month,
        "prepaid_liability_cny": format_cny(int(paid["total"])),
        "debt_cny": format_cny(int(debt["total"])),
        "recharged_cny": format_cny(int(recharged["total"])),
        "consumed_cny": format_cny(int(consumed["total"])),
        "card_recognized_cny": format_cny(cards["recognized_sale_micro_cny"]),
        "card_deferred_cny": format_cny(cards["deferred_sale_micro_cny"]),
        "card_discount_cny": format_cny(cards["discount_micro_cny"]),
        "card_unredeemed_face_cny": format_cny(cards["unredeemed_face_micro_cny"]),
        "card_reversal_cny": format_cny(cards["reversal_sale_micro_cny"]),
        "card_unredeemed_count": cards["unredeemed_count"],
        "card_redeemed_count": cards["redeemed_count"],
    }


@router.get("/finance/month-end", summary="Preview the month or read its locked totals")
def month_end(
    month: BillingMonth,
    _user: User = Depends(require_permission("billing.finance")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    from octop.infra.credits.finance import month_report

    return month_report(server.services.db, month)


@router.post("/finance/month-end/lock", summary="Lock a completed month and its user statements")
def lock_month(
    month: BillingMonth,
    user: User = Depends(require_permission("billing.approve")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    from octop.infra.credits.finance import month_report

    return month_report(server.services.db, month, lock_by=user.id)


@router.get("/invoices", summary="List invoice requests")
def invoices(
    _user: User = Depends(require_permission("billing.finance")), server: Any = Depends(get_server)
) -> dict[str, Any]:
    with server.services.db.connect() as conn:
        return {
            "items": [
                dict(row)
                for row in conn.execute(
                    "SELECT i.*,u.username FROM credit_invoice_requests i LEFT JOIN users u ON u.id=i.user_id ORDER BY i.id DESC LIMIT 200"
                )
            ]
        }


class InvoiceReview(BaseModel):
    status: Literal["issued", "mailed", "rejected"]
    reference: str = Field(min_length=1, max_length=180)


@router.post("/invoices/{invoice_id}/review", summary="Record invoice issue, mailing or rejection")
def review_invoice(
    invoice_id: int,
    body: InvoiceReview,
    user: User = Depends(require_permission("billing.finance")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    from octop.infra.credits.finance import review_invoice as record_review

    return record_review(
        server.services.db,
        invoice_id,
        reviewer=user.id,
        status=body.status,
        reference=body.reference,
    )


class ImportBody(BaseModel):
    batch_no: str = Field(min_length=1, max_length=80)
    csv_text: str = Field(min_length=1, max_length=2_000_000)


@router.post(
    "/recharge-orders/batch",
    summary="Validate or submit an enterprise recharge CSV for independent review",
)
def import_orders(
    body: ImportBody,
    dry_run: bool = True,
    user: User = Depends(require_permission("billing.finance")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    from octop.infra.credits.operations import import_recharges

    return import_recharges(
        server.services.db, body.csv_text, body.batch_no, user.id, dry_run=dry_run
    )


class LimitsBody(BaseModel):
    daily_cap_micro_cny: int | None = Field(None, ge=0, le=2**63 - 1)
    monthly_cap_micro_cny: int | None = Field(None, ge=0, le=2**63 - 1)
    low_balance_threshold_micro_cny: int | None = Field(None, ge=0, le=2**63 - 1)
    auto_freeze_on_debt: bool = False


@router.patch("/wallets/{user_id}/limits", summary="Set wallet spending and notification limits")
def change_limits(
    user_id: int,
    body: LimitsBody,
    user: User = Depends(require_permission("billing.operate")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    from octop.infra.credits.billing import lock_account

    values = body.model_dump(exclude_unset=True)
    db = server.services.db
    with db.transaction() as conn:
        if not conn.execute("SELECT id FROM users WHERE id=?", (user_id,)).fetchone():
            raise MossworkError(ErrorCode.NOT_FOUND, "user not found")
        lock_account(conn, user_id, now_ts(), db.dialect)
        if values:
            if "auto_freeze_on_debt" in values:
                values["auto_freeze_on_debt"] = int(values["auto_freeze_on_debt"])
            assignments = ", ".join(f"{key}=?" for key in values)
            conn.execute(
                f"UPDATE credit_accounts SET {assignments},updated_at=? WHERE user_id=?",
                (*values.values(), now_ts(), user_id),
            )
            conn.execute(
                "INSERT INTO audit_log(ts,actor,action,target,payload) VALUES(?,?,'credits.limits',?,?)",
                (now_ts(), str(user.id), str(user_id), json.dumps(values)),
            )
    return values


class SpikeRule(BaseModel):
    user_id: int = Field(gt=0)
    hourly_micro_cny: int = Field(gt=0, le=2**63 - 1)
    freeze_on_spike: bool = False


@router.put("/billing/alert-rules", summary="Configure hourly consumption alerts")
def set_alert(
    body: SpikeRule,
    _user: User = Depends(require_permission("billing.operate")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    with server.services.db.transaction() as conn:
        if not conn.execute("SELECT 1 FROM users WHERE id=?", (body.user_id,)).fetchone():
            raise MossworkError(ErrorCode.NOT_FOUND, "user not found")
        conn.execute(
            """INSERT INTO billing_alert_rules(user_id,hourly_micro_cny,freeze_on_spike) VALUES(?,?,?)
              ON CONFLICT(user_id) DO UPDATE SET hourly_micro_cny=excluded.hourly_micro_cny, freeze_on_spike=excluded.freeze_on_spike""",
            (body.user_id, body.hourly_micro_cny, int(body.freeze_on_spike)),
        )
    return body.model_dump()


@router.get("/billing/alert-rules", summary="List hourly spending rules")
def list_rules(
    _user: User = Depends(require_permission("billing.operate")), server: Any = Depends(get_server)
) -> dict[str, Any]:
    with server.services.db.connect() as conn:
        return {
            "items": [
                dict(r)
                for r in conn.execute(
                    "SELECT r.*,u.username FROM billing_alert_rules r LEFT JOIN users u ON u.id=r.user_id ORDER BY r.user_id"
                )
            ]
        }


@router.get("/billing/alerts", summary="Review billing alerts")
def list_alerts(
    _user: User = Depends(require_permission("billing.operate")), server: Any = Depends(get_server)
) -> dict[str, Any]:
    with server.services.db.connect() as conn:
        return {
            "items": [
                dict(r)
                for r in conn.execute(
                    "SELECT a.*,u.username FROM billing_alerts a LEFT JOIN users u ON u.id=a.user_id ORDER BY a.id DESC LIMIT 200"
                )
            ]
        }


class BudgetBody(BaseModel):
    model_ref: str = Field(min_length=1, max_length=240)
    daily_micro_cny: int = Field(gt=0, le=2**63 - 1)


@router.put("/billing/model-budgets", summary="Set a model's daily budget")
def set_budget(
    body: BudgetBody,
    user: User = Depends(require_permission("billing.pricing")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    ref = body.model_ref.strip()
    with server.services.db.transaction() as conn:
        if "/" not in ref and not ref.startswith("plugin:"):
            pricing = lookup_pricing(conn, ref, now_ts())
            if pricing is None:
                raise MossworkError(
                    ErrorCode.MODEL_PRICING_MISSING, "model pricing missing", status=422
                )
            ref = pricing.model_ref
        conn.execute(
            """INSERT INTO model_budgets(model_ref,daily_micro_cny,updated_by,updated_at) VALUES(?,?,?,?)
               ON CONFLICT(model_ref) DO UPDATE SET daily_micro_cny=excluded.daily_micro_cny,updated_by=excluded.updated_by,updated_at=excluded.updated_at""",
            (ref, body.daily_micro_cny, user.id, now_ts()),
        )
    return {**body.model_dump(), "model_ref": ref}


class PartnerBody(BaseModel):
    name: str = Field(min_length=1, max_length=180)
    discount_ppm: int = Field(ge=1, le=1_000_000)
    settlement: Literal["prepaid", "net_terms"] = "prepaid"
    credit_limit_micro_cny: int = Field(default=0, ge=0, le=2**63 - 1)


@router.post("/channel-partners", summary="Register a prepaid card distributor")
def register_partner(
    body: PartnerBody,
    _user: User = Depends(require_permission("billing.finance")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    ts = now_ts()
    with server.services.db.transaction() as conn:
        row = conn.execute(
            """INSERT INTO channel_partners(name,settlement,discount_ppm,credit_limit_micro_cny,created_at,updated_at) VALUES(?,?,?,?,?,?) RETURNING id""",
            (body.name, body.settlement, body.discount_ppm, body.credit_limit_micro_cny, ts, ts),
        ).fetchone()
        return {"id": int(row["id"]), **body.model_dump()}


@router.get("/channel-partners", summary="List card distributors and settlement terms")
def partners(
    _user: User = Depends(require_permission("billing.finance")), server: Any = Depends(get_server)
) -> dict[str, Any]:
    with server.services.db.connect() as conn:
        return {
            "items": [
                dict(r) for r in conn.execute("SELECT * FROM channel_partners ORDER BY id DESC")
            ]
        }


@router.get(
    "/card-batches/{batch_id}/reconciliation",
    summary="Reconcile prepaid card inventory and collections",
)
def batch_report(
    batch_id: int,
    _user: User = Depends(require_permission("billing.finance")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    with server.services.db.connect() as conn:
        batch = conn.execute(
            "SELECT * FROM prepaid_card_batches WHERE id=?", (batch_id,)
        ).fetchone()
        if batch is None:
            raise MossworkError(ErrorCode.NOT_FOUND, "batch not found")
        states = {
            r["status"]: int(r["n"])
            for r in conn.execute(
                "SELECT status,COUNT(*) AS n FROM prepaid_cards WHERE batch_id=? GROUP BY status",
                (batch_id,),
            )
        }
        receipts = conn.execute(
            "SELECT COALESCE(SUM(amount_received_micro_cny),0),COALESCE(SUM(quantity),0) FROM prepaid_card_stock_outs WHERE batch_id=?",
            (batch_id,),
        ).fetchone()
        return {
            "batch_no": batch["batch_no"],
            "counts": states,
            "received_micro_cny": int(receipts[0]),
            "outstanding_micro_cny": int(receipts[1]) * int(batch["sale_price_micro_cny"])
            - int(receipts[0]),
        }


@router.get("/finance/margin", summary="Group recognized revenue, marketing consumption and cost")
def margins(
    start: int | None = Query(default=None, alias="from", ge=0),
    end: int | None = Query(default=None, alias="to", gt=0),
    month: BillingMonth | None = None,
    group_by: Literal["model", "day", "campaign"] = "model",
    _user: User = Depends(require_permission("billing.finance")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    from octop.infra.credits.finance import margin_rows
    from octop.infra.credits.recharge import shanghai_month_bounds

    if month is not None:
        start, end = shanghai_month_bounds(month)
    if start is None or end is None or start >= end:
        raise MossworkError(ErrorCode.RECHARGE_STATE_INVALID, "invalid time range", status=422)
    with server.services.db.connect() as conn:
        return {"items": margin_rows(conn, start, end, group_by)}


@router.get("/finance/export.xlsx", summary="Download the monthly eight-sheet finance workbook")
def finance_workbook(
    month: BillingMonth,
    _user: User = Depends(require_permission("billing.finance")),
    server: Any = Depends(get_server),
) -> RawResponse:
    from octop.infra.credits.finance import export_month

    return RawResponse(
        export_month(server.services.db, month),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": f'attachment; filename="finance_{month.replace("-", "")}.xlsx"'
        },
    )


@router.post(
    "/refunds/{refund_id}/pay-original",
    summary="Return an approved online refund through the original channel",
)
def original_refund(
    refund_id: int,
    user: User = Depends(require_permission("billing.finance")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    from octop.infra.payments.webhook import pay_original_refund

    return pay_original_refund(
        server.services.db,
        refund_id,
        user.id,
        secret_repo=server.services.secret_repo,
        fuiou_config=server.services.config.fuiou,
    )


@router.get(
    "/payments/reconciliation",
    summary="Compare channel receipts and posted transactions for a day",
)
def channel_report(
    day: BillingDay,
    provider: str = "mock",
    _user: User = Depends(require_permission("billing.finance")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    from octop.infra.payments.webhook import channel_reconciliation

    return channel_reconciliation(server.services.db, day, provider)


@router.post(
    "/recharge-orders/{order_id}/sync",
    summary="Check an online payment and credit a confirmed order",
)
def sync_order(
    order_id: int,
    _user: User = Depends(require_permission("billing.finance")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    service = _recharge(server)
    row = service._load_order(order_id)
    return service.get_user_order(row["user_id"], row["order_no"], query=True)


class ChannelConfig(BaseModel):
    settings: dict[str, str] = Field(repr=False)


@router.put(
    "/payments/channels/{method}",
    summary="Configure a payment channel without returning merchant credentials",
)
def put_channel(
    method: str,
    body: ChannelConfig,
    _user: User = Depends(require_permission("billing.finance")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    from octop.infra.payments.fuiou import METHODS, configure

    if method != "fuiou" and method not in METHODS:
        raise MossworkError(
            ErrorCode.RECHARGE_STATE_INVALID, "Unsupported payment gateway", status=422
        )
    configure(server.services.secret_repo, body.settings, server.services.config.fuiou)
    return {"method": method, "configured": True}


@router.get("/payments/channels", summary="List configured merchant channels")
def list_channels(
    _user: User = Depends(require_permission("billing.finance")), server: Any = Depends(get_server)
) -> dict[str, Any]:
    from octop.infra.payments.fuiou import METHODS, configured

    ready = configured(server.services.secret_repo, server.services.config.fuiou)

    return {
        "items": [
            {
                "method": m,
                "configured": ready,
            }
            for m in METHODS
        ]
    }


class ChannelStatement(BaseModel):
    csv_text: str = Field(min_length=1, max_length=10_000_000)


@router.post(
    "/payments/reconciliation",
    summary="Import a normalized channel settlement file and identify discrepancies",
)
def reconcile_statement(
    body: ChannelStatement,
    day: BillingDay,
    provider: str = Query(min_length=1, max_length=40),
    user: User = Depends(require_permission("billing.finance")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    from octop.infra.payments.webhook import import_statement

    return import_statement(
        server.services.db, day=day, provider=provider, statement=body.csv_text, actor=user.id
    )


@router.post(
    "/billing/alerts/{alert_id}/resolve", summary="Record resolution of a billing discrepancy"
)
def resolve_alert(
    alert_id: int,
    user: User = Depends(require_permission("billing.finance")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    with server.services.db.transaction() as conn:
        row = conn.execute(
            "UPDATE billing_alerts SET resolved_at=COALESCE(resolved_at,?),resolved_by=COALESCE(resolved_by,?) WHERE id=? RETURNING resolved_at,resolved_by",
            (now_ts(), user.id, alert_id),
        ).fetchone()
        if row is None:
            raise MossworkError(ErrorCode.NOT_FOUND, "alert not found")
        return dict(row)


class ReceiptReference(BaseModel):
    reference: str = Field(min_length=1, max_length=180, pattern=r"\S")


class BatchCollection(ReceiptReference):
    amount_cny: CnyAmount


@router.post(
    "/card-batches/{batch_id}/collections", summary="Record an outstanding distributor receipt once"
)
def collect(
    batch_id: int,
    body: BatchCollection,
    user: User = Depends(require_permission("billing.finance")),
    server: Any = Depends(get_server),
) -> dict[str, int]:
    from octop.infra.credits.finance import record_collection

    return record_collection(
        server.services.db, batch_id, _micro(body.amount_cny), body.reference.strip(), user.id
    )


@router.post(
    "/refunds/{refund_id}/red-invoice", summary="Record an approved refund invoice reversal"
)
def reverse_invoice(
    refund_id: int,
    body: ReceiptReference,
    user: User = Depends(require_permission("billing.finance")),
    server: Any = Depends(get_server),
) -> dict[str, str]:
    from octop.infra.credits.finance import register_red_invoice

    return register_red_invoice(server.services.db, refund_id, body.reference.strip(), user.id)
