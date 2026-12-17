"""Standalone phone SMS login shared by H5, web, and the desktop shell."""

from __future__ import annotations

import asyncio
import os
import threading
import time
from typing import Any, Literal

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, Field

from octop.api.deps import extract_raw_token, get_server, resolve_user_from_token, sign_token
from octop.api.routers.auth import _client_ip, _user_json
from octop.api.routers.desktop_phone_challenge import router as desktop_challenge_router
from octop.infra.auth.phone_sms import PhoneSmsService
from octop.infra.auth.turnstile import ensure_turnstile, public_turnstile
from octop.infra.errors import ErrorCode, MossworkError
from octop.infra.identity.phone_auth import normalize_phone
from octop.infra.promos.service import PromoService

router = APIRouter()
router.include_router(desktop_challenge_router)
_login_hits: dict[str, list[float]] = {}
_login_lock = threading.Lock()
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


def reset_phone_login_limits() -> None:
    with _login_lock:
        _login_hits.clear()


def enforce_phone_login_limit(ip: str, phone: str) -> None:
    """Bound passwordless login attempts by client address and phone number."""
    try:
        limit = int(os.environ.get("MOSSWORK_PHONE_LOGIN_LIMIT", "10"))
        window = int(os.environ.get("MOSSWORK_PHONE_LOGIN_WINDOW", "600"))
    except ValueError:
        limit, window = 10, 600
    if limit <= 0:
        return
    now = time.time()
    with _login_lock:
        _prune_hits(_login_hits, now, window)
        for key in (f"ip:{ip or 'unknown'}", f"phone:{phone}"):
            recent = [stamp for stamp in _login_hits.get(key, []) if now - stamp < window]
            if len(recent) >= limit:
                raise MossworkError(
                    ErrorCode.SMS_RATE_LIMITED, "too many login attempts", status=429
                )
            recent.append(now)
            _login_hits[key] = recent


class SendCodeBody(BaseModel):
    phone: str = Field(min_length=5, max_length=32)
    purpose: Literal["login", "event_claim"] = "login"
    captcha_token: str | None = None
    qr_token: str | None = Field(default=None, min_length=8, max_length=64)


class PhoneLoginBody(BaseModel):
    phone: str = Field(min_length=5, max_length=32)
    code: str = Field(min_length=6, max_length=6)


def _no_referrer(response: Response) -> None:
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Cache-Control"] = "no-store"


def _mask_phone(phone: str | None) -> str | None:
    if not phone or len(phone) < 7:
        return phone
    return f"{phone[:3]}****{phone[-4:]}"


def _promo(server: Any, *, fallback_base: str = "") -> PromoService:
    base = server.services.config.company_url or fallback_base
    return PromoService(server.services.db, base_url=base)


@router.get("/phone/captcha", summary="Public Turnstile config for phone login")
async def phone_captcha(response: Response) -> dict[str, Any]:
    _no_referrer(response)
    return public_turnstile()


@router.post("/phone/send-code", summary="Send a standalone phone verification code")
async def send_code(
    body: SendCodeBody,
    request: Request,
    response: Response,
    server: Any = Depends(get_server),
) -> dict[str, int]:
    _no_referrer(response)
    await ensure_turnstile(body.captcha_token, _client_ip(request))

    def deliver() -> dict[str, int]:
        campaign_id = None
        if body.purpose == "event_claim" and body.qr_token:
            view = _promo(server).public_view(body.qr_token)
            if not (view["voucher"]["can_claim"] or view["voucher"]["can_recover"]):
                raise MossworkError(ErrorCode.CAMPAIGN_INACTIVE, "voucher unavailable")
            campaign_id = int(view["campaign"]["id"])
        return PhoneSmsService.from_services(server.services).send_code(
            body.phone, body.purpose, client_ip=_client_ip(request), campaign_id=campaign_id
        )

    return await asyncio.get_running_loop().run_in_executor(None, deliver)


@router.post("/phone/login", summary="Sign in with a phone verification code")
async def phone_login(
    body: PhoneLoginBody,
    request: Request,
    response: Response,
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    _no_referrer(response)
    phone = normalize_phone(body.phone) or ""
    enforce_phone_login_limit(_client_ip(request), phone)
    service = PhoneSmsService.from_services(server.services)
    phone = service.verify(body.phone, "login", body.code)
    row = server.services.user_repo.get_by_phone(phone)
    if row is None:
        raise MossworkError(ErrorCode.PHONE_AUTH_FAILED, "phone is not registered", status=404)
    return _phone_session(server, row)


def _phone_session(server: Any, row: Any) -> dict[str, Any]:
    if row.disabled:
        raise MossworkError(ErrorCode.USER_DISABLED, "user disabled")
    secret = server.services.secret_repo.get("jwt")
    if secret is None:
        raise MossworkError(ErrorCode.INTERNAL_ERROR, "jwt secret missing")
    ttl = server.services.config.access_token_ttl_seconds
    token = sign_token(secret, sub=row.id, uname=row.username, role=row.role, ttl_seconds=ttl)
    user = server.user_manager.get_by_id(row.id)
    if user is None:
        raise MossworkError(ErrorCode.USER_DISABLED, "user disabled")
    payload = _user_json(user, locale=row.locale)
    payload["phone"] = _mask_phone(row.phone)
    return {
        "access_token": token,
        "token_type": "Bearer",
        "expires_in": ttl,
        "user": payload,
        "pending_vouchers_count": _promo(server).pending_count(row.id),
    }


class ClaimSession(BaseModel):
    access_token: str
    token_type: Literal["Bearer"]
    expires_in: int
    user: dict[str, Any]
    pending_vouchers_count: int
    voucher_status: str | None
    voucher_code: str


class ClaimLoginBody(BaseModel):
    handoff_token: str = Field(min_length=1, max_length=128, pattern=r"^ht_[A-Za-z0-9_-]+$")
    confirm_switch: bool = False


@router.post(
    "/phone/handoff",
    response_model=ClaimSession,
    summary="Sign in from a verified claim in the same browser",
)
def claim_login(
    body: ClaimLoginBody, request: Request, response: Response, server: Any = Depends(get_server)
) -> dict[str, Any]:
    _no_referrer(response)
    cookie = "promo_browser_" + body.handoff_token
    secret = request.cookies.get(cookie)
    if not secret:
        raise MossworkError(ErrorCode.HANDOFF_INVALID, "browser binding missing")
    raw = extract_raw_token(authorization=request.headers.get("authorization"), access_token=None)
    current = resolve_user_from_token(server, raw).id if raw and not body.confirm_switch else None
    claim = _promo(server).consume_handoff(
        body.handoff_token, browser_secret=secret, current_user_id=current
    )
    row = server.services.user_repo.get_by_phone(claim["phone"])
    if row is None or row.id != claim["user_id"]:
        raise MossworkError(ErrorCode.HANDOFF_INVALID, "claim account changed")
    enforce_phone_login_limit(_client_ip(request), claim["phone"])
    response.delete_cookie(cookie, path="/api/auth/phone/handoff", httponly=True, samesite="strict")
    return {
        **_phone_session(server, row),
        "voucher_status": claim["voucher_status"],
        "voucher_code": claim["voucher_code"],
    }


@router.get("/phone/handoff", summary="Prefill phone login from a claim link")
def consume_handoff(
    response: Response,
    handoff_token: str,
    server: Any = Depends(get_server),
) -> dict[str, Any]:
    _no_referrer(response)
    consumed = _promo(server).consume_handoff(handoff_token)
    phone = str(consumed["phone"])
    return {
        "phone": phone,
        "phone_masked": _mask_phone(phone),
        "next_send_in": consumed["next_send_in"],
        "voucher_code": consumed["voucher_code"],
        "voucher_status": consumed["voucher_status"],
    }


def normalize_login_phone(raw: str) -> str:
    phone = normalize_phone(raw)
    if phone is None:
        raise MossworkError(ErrorCode.PHONE_AUTH_FAILED, "invalid phone", status=400)
    return phone
