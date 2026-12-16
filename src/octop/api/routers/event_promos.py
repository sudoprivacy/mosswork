"""Public event claim API and operator campaign administration."""

from __future__ import annotations

import asyncio
import logging
import os
import secrets
import threading
import time
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.responses import Response as RawResponse
from pydantic import BaseModel, Field, field_validator, model_validator

from octop import __version__
from octop.api.common.content_disposition import content_disposition
from octop.api.deps import get_server, require_admin, require_permission
from octop.api.routers.auth import _client_ip, matching_client_downloads
from octop.api.routers.auth_phone import _promo
from octop.infra.auth.phone_sms import PhoneSmsService
from octop.infra.auth.turnstile import public_turnstile
from octop.infra.credits.billing import cny_to_micro, settle_usage
from octop.infra.credits.reconcile import (
    build_reconciliation_xlsx,
    reconciliation_campaigns,
    reconciliation_download_name,
    reconciliation_overview,
)
from octop.infra.errors import ErrorCode, MossworkError
from octop.infra.users.identity import User

public_router = APIRouter(dependencies=[])
admin_router = APIRouter()
logger = logging.getLogger(__name__)

_hits: dict[str, list[float]] = {}
_hits_lock = threading.Lock()
_MAX_HIT_KEYS = 4096


def _prune_hits(store: dict[str, list[float]], now: float, window: float) -> None:
    stale = [key for key, stamps in store.items() if not stamps or now - stamps[-1] >= window]
    for key in stale:
        store.pop(key, None)
    overflow = len(store) - _MAX_HIT_KEYS
    if overflow <= 0:
        return
    oldest = sorted(store, key=lambda key: store[key][-1] if store[key] else 0)
    for key in oldest[:overflow]:
        store.pop(key, None)


def _no_referrer(response: Response) -> None:
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Cache-Control"] = "no-store"


def _burst(ip: str) -> None:
    raw = os.environ.get("MOSSWORK_PUBLIC_EVENT_RATE_LIMIT", "60").strip()
    try:
        limit = int(raw)
    except ValueError:
        limit = 60
    if limit <= 0:
        return
    now = time.time()
    with _hits_lock:
        _prune_hits(_hits, now, 60)
        recent = [stamp for stamp in _hits.get(ip, []) if now - stamp < 60]
        if len(recent) >= limit:
            raise MossworkError(ErrorCode.SMS_RATE_LIMITED, "too many requests", status=429)
        recent.append(now)
        _hits[ip] = recent


class ClaimBody(BaseModel):
    qr_token: str = Field(min_length=8, max_length=64)
    phone: str = Field(min_length=5, max_length=32)
    code: str = Field(min_length=6, max_length=6)
    display_name: str | None = Field(default=None, max_length=80)
    captcha_token: str | None = None


class CampaignBody(BaseModel):
    default_daily_cap_micro_cny: int | None = Field(None, ge=0, le=2**63 - 1)
    slug: str = Field(min_length=1, max_length=80)
    name: str = Field(min_length=1, max_length=120)
    subtitle: str | None = None
    amount_cny: str = "1000.00"
    valid_days: int = Field(default=365, gt=0)
    grant_model_refs: list[str] = Field(default_factory=list)
    grant_role_id: str | None = None
    max_claims_per_user: int = Field(default=1, gt=0)
    auto_redeem_on_claim: bool = True
    require_credit_billing: bool = True
    status: Literal["draft", "active", "paused", "ended"] = "draft"
    starts_at: int | None = None
    ends_at: int | None = None

    @field_validator("amount_cny")
    @classmethod
    def _valid_amount(cls, value: str) -> str:
        try:
            if Decimal(value).is_finite() and 0 < cny_to_micro(value) <= 2**63 - 1:
                return value
        except (ValueError, InvalidOperation):
            pass
        raise ValueError("enter a positive CNY amount")


class CampaignPatch(BaseModel):
    default_daily_cap_micro_cny: int | None = Field(None, ge=0, le=2**63 - 1)
    name: str | None = None
    subtitle: str | None = None
    status: Literal["draft", "active", "paused", "ended"] | None = None
    starts_at: int | None = None
    ends_at: int | None = None
    grant_model_refs: list[str] | None = None
    grant_role_id: str | None = None
    max_claims_per_user: int | None = Field(default=None, gt=0)
    auto_redeem_on_claim: bool | None = None

    @model_validator(mode="after")
    def _required_if_set(self) -> CampaignPatch:
        for key in self.model_fields_set - {"starts_at", "ends_at", "subtitle", "grant_role_id"}:
            if getattr(self, key) is None:
                raise ValueError(f"{key} cannot be null")
        return self


class BatchBody(BaseModel):
    count: int = Field(ge=1, le=5000)
    batch_no: str = Field(min_length=1, max_length=64)
    code_prefix: str = ""


class RevokeBody(BaseModel):
    note: str | None = None


class AdminVoucher(BaseModel):
    id: int
    voucher_code: str
    status: str
    claimed_at: int | None
    redeemed_at: int | None


class ListedVoucher(AdminVoucher):
    batch_no: str
    claimed_by_user_id: int | None
    user_name: str | None
    user_phone: str | None


class VoucherPage(BaseModel):
    items: list[ListedVoucher]
    total: int


class VoucherLookup(AdminVoucher):
    campaign_id: int
    campaign_slug: str
    campaign_name: str
    claimed_phone_masked: str | None


@public_router.get("/vouchers/{qr_token}", summary="Public gift-card landing state")
async def public_voucher(
    qr_token: str,
    request: Request,
    response: Response,
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    _no_referrer(response)
    _burst(_client_ip(request))
    payload = _promo(server).public_view(qr_token)
    payload["captcha"] = public_turnstile()
    return payload


@public_router.post("/claim", summary="Claim a gift card with a verified phone")
async def claim_voucher(
    body: ClaimBody,
    request: Request,
    response: Response,
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    _no_referrer(response)
    _burst(_client_ip(request))
    browser_secret = secrets.token_urlsafe(32)
    result = await asyncio.to_thread(_verified_claim, server, body, browser_secret)
    handoff = result["web_login_url"].rsplit("handoff_token=", 1)[1]
    response.set_cookie(
        "promo_browser_" + handoff,
        browser_secret,
        max_age=300,
        httponly=True,
        secure=request.scope.get("scheme") == "https"
        or str(server.services.config.company_url or "").startswith("https://"),
        samesite="strict",
        path="/api/auth/phone/handoff",
    )
    if result["is_new_user"] or result["auto_redeemed"]:
        server.promo_assistants.notify()
    return result


def _verified_claim(
    server: Any, body: ClaimBody, browser_secret: str | None = None
) -> dict[str, Any]:
    # Turnstile is single-use. send-code already consumed it; claim only checks the SMS code.
    started = time.perf_counter()
    sms = PhoneSmsService.from_services(server.services)
    phone = sms.verify(body.phone, "event_claim", body.code)
    verified = time.perf_counter()
    result = _promo(server).claim(
        qr_token=body.qr_token,
        phone=phone,
        display_name=body.display_name,
        browser_secret=browser_secret,
    )
    claimed = time.perf_counter()
    user_id = int(result.pop("user_id"))
    downloads = matching_client_downloads(server)
    result["client_downloads"] = (
        downloads.model_dump(exclude={"configured"})
        if downloads is not None
        else {"version": __version__, "windows_url": None, "macos_url": None}
    )
    logger.info(
        "Voucher claim user_id=%d new=%s auto_redeemed=%s verify_ms=%.0f claim_ms=%.0f "
        "downloads_ms=%.0f",
        user_id,
        result["is_new_user"],
        result["auto_redeemed"],
        (verified - started) * 1000,
        (claimed - verified) * 1000,
        (time.perf_counter() - claimed) * 1000,
    )
    return result


class CampaignRoleOption(BaseModel):
    value: str
    label: str


@admin_router.get(
    "/grant-roles",
    response_model=list[CampaignRoleOption],
    summary="List roles assignable to new campaign accounts",
)
def grant_roles(
    user: User = Depends(require_permission("promo_campaigns")), server: Any = Depends(get_server)
) -> list[dict[str, str]]:
    allowed = None if user.is_admin else set(user.permissions)
    return _promo(server).grant_roles(allowed)


@admin_router.get("/campaigns", summary="List campaigns")
async def list_campaigns(
    _user: User = Depends(require_permission("promo_campaigns")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    return {"items": _promo(server).list_campaigns()}


@admin_router.post("/campaigns", summary="Create an external event campaign")
async def create_campaign(
    body: CampaignBody,
    user: User = Depends(require_permission("promo_campaigns")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    payload = body.model_dump()
    payload["amount_micro_cny"] = cny_to_micro(body.amount_cny)
    return _promo(server).create_campaign(
        user.id, payload, allowed_permissions=None if user.is_admin else set(user.permissions)
    )


@admin_router.get("/campaigns/{campaign_id}", summary="Campaign totals")
async def get_campaign(
    campaign_id: int,
    _user: User = Depends(require_permission("promo_campaigns")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    return _promo(server).campaign_detail(campaign_id)


@admin_router.patch("/campaigns/{campaign_id}", summary="Update a campaign")
async def patch_campaign(
    campaign_id: int,
    body: CampaignPatch,
    user: User = Depends(require_permission("promo_campaigns")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    return _promo(server).update_campaign(
        campaign_id,
        body.model_dump(exclude_unset=True),
        actor_id=user.id,
        allowed_permissions=None if user.is_admin else set(user.permissions),
    )


@admin_router.post(
    "/campaigns/{campaign_id}/vouchers/batch", summary="Issue one-card-one-code vouchers"
)
async def issue_batch(
    campaign_id: int,
    body: BatchBody,
    user: User = Depends(require_permission("promo_campaigns")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    return _promo(server).issue_batch(
        campaign_id,
        count=body.count,
        batch_no=body.batch_no,
        code_prefix=body.code_prefix,
        actor_id=user.id,
        allowed_permissions=None if user.is_admin else set(user.permissions),
    )


@admin_router.get(
    "/campaigns/{campaign_id}/vouchers",
    summary="List vouchers in a campaign, newest first",
    response_model=VoucherPage,
)
async def list_vouchers(
    campaign_id: int,
    page: int = Query(default=1, ge=1, le=2**31 - 1),
    page_size: int = Query(default=200, ge=1, le=500),
    _user: User = Depends(require_permission("promo_campaigns")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    items, total = _promo(server).voucher_page(campaign_id, page=page, page_size=page_size)
    return {"items": items, "total": total}


@admin_router.get(
    "/campaigns/{campaign_id}/reconciliation",
    summary="Campaign reconciliation snapshot",
)
def campaign_reconciliation(
    campaign_id: int,
    start: int | None = None,
    end: int | None = None,
    user: User = Depends(require_permission("billing.finance")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    return reconciliation_overview(
        server.services.db,
        campaign_id=campaign_id,
        start=start,
        end=end,
        include_phone=user.role == "admin",
    )


@admin_router.get(
    "/campaigns/{campaign_id}/vouchers/export",
    summary="Download voucher CSV or individual QR images in a ZIP archive",
)
def export_vouchers(
    campaign_id: int,
    request: Request,
    batch_no: str | None = None,
    format: Literal["csv", "zip"] = Query(default="csv"),  # noqa: A002
    _user: User = Depends(require_permission("promo_campaigns")),
    server: Any = Depends(get_server),
) -> RawResponse:
    service = _promo(server, fallback_base=str(request.base_url))
    if format == "zip":
        content = service.export_zip(campaign_id, batch_no)
        media = "application/zip"
        filename = f"vouchers-{campaign_id}.zip"
    else:
        content = service.export_csv(campaign_id, batch_no)
        media = "text/csv; charset=utf-8"
        filename = f"vouchers-{campaign_id}.csv"
    return RawResponse(
        content,
        media_type=media,
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Referrer-Policy": "no-referrer",
        },
    )


@admin_router.get(
    "/vouchers/{voucher_id}/qr.png",
    summary="Download one voucher QR image",
    description="Administrators can download a standalone PNG containing this voucher’s public claim URL.",
    response_class=RawResponse,
    responses={200: {"content": {"image/png": {"schema": {"type": "string", "format": "binary"}}}}},
)
def download_voucher_qr(
    voucher_id: int,
    request: Request,
    _user: User = Depends(require_permission("promo_campaigns")),
    server: Any = Depends(get_server),
) -> RawResponse:
    return RawResponse(
        _promo(server, fallback_base=str(request.base_url)).voucher_png(voucher_id),
        media_type="image/png",
        headers={
            "Content-Disposition": f'attachment; filename="voucher-{voucher_id}.png"',
            "Cache-Control": "no-store",
        },
    )


@admin_router.post("/vouchers/{voucher_id}/revoke", summary="Revoke an unredeemed voucher")
async def revoke_voucher(
    voucher_id: int,
    body: RevokeBody,
    user: User = Depends(require_permission("promo_campaigns")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    return _promo(server).revoke(voucher_id, actor_id=user.id, note=body.note)


@admin_router.get(
    "/vouchers/lookup",
    summary="Look up a voucher by code or QR token",
    response_model=VoucherLookup,
)
async def lookup_voucher(
    q: str = Query(min_length=1, max_length=80),
    _user: User = Depends(require_permission("promo_campaigns")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    return _promo(server).lookup_voucher(q)


def _export_zone(server: Any) -> str:
    name = "UTC"
    config = getattr(server, "config", None)
    configured = getattr(config, "default_timezone", None) if config is not None else None
    if isinstance(configured, str) and configured.strip():
        name = configured.strip()
    return name


def _export_day(server: Any) -> str:
    try:
        zone = ZoneInfo(_export_zone(server))
    except ZoneInfoNotFoundError:
        zone = ZoneInfo("UTC")
    return datetime.now(zone).strftime("%Y%m%d")


class ReconciliationCampaign(BaseModel):
    id: int
    name: str
    slug: str


@admin_router.get("/reconciliation/campaigns", summary="List campaign filters for reconciliation")
def list_reconciliation_campaigns(
    _user: User = Depends(require_permission("billing.finance")),
    server: Any = Depends(get_server),
) -> dict[str, list[ReconciliationCampaign]]:
    items = reconciliation_campaigns(server.services.db)
    return {"items": [ReconciliationCampaign.model_validate(item) for item in items]}


@admin_router.get("/reconciliation", summary="Campaign reconciliation snapshot")
def reconciliation_snapshot(
    campaign_id: int | None = None,
    start: int | None = None,
    end: int | None = None,
    user: User = Depends(require_permission("billing.finance")),
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    return reconciliation_overview(
        server.services.db,
        campaign_id=campaign_id,
        start=start,
        end=end,
        include_phone=user.role == "admin",
    )


@admin_router.get("/reconciliation/export.xlsx", summary="Export campaign reconciliation")
def export_reconciliation(
    campaign_id: int | None = None,
    start: int | None = None,
    end: int | None = None,
    _user: User = Depends(require_permission("billing.finance")),
    server: Any = Depends(get_server),
) -> RawResponse:
    filename = reconciliation_download_name(server.services.db, campaign_id, _export_day(server))
    content = build_reconciliation_xlsx(
        server.services.db,
        campaign_id=campaign_id,
        start=start,
        end=end,
        tz=_export_zone(server),
    )
    return RawResponse(
        content,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": content_disposition(filename),
            "Referrer-Policy": "no-referrer",
        },
    )


class SettlementRetryResult(BaseModel):
    usage_log_id: int
    debited_micro_cny: int = Field(description="Credit newly debited by this attempt, in micro-CNY")


@admin_router.post(
    "/reconciliation/settlements/{usage_log_id}/retry",
    summary="Retry a recorded usage settlement",
    description="Reprocesses one usage record with its recorded price. Retrying a settled record is idempotent.",
    response_model=SettlementRetryResult,
)
def retry_settlement(
    usage_log_id: int,
    _user: User = Depends(require_admin()),
    server: Any = Depends(get_server),
) -> SettlementRetryResult:
    debit = settle_usage(server.services.db, usage_log_id=usage_log_id)
    return SettlementRetryResult(usage_log_id=usage_log_id, debited_micro_cny=debit)
