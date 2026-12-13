"""Standalone phone SMS login shared by H5, web, and the desktop shell."""

from __future__ import annotations

import asyncio
import os
import threading
import time
from typing import Any, Literal

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, Field

from octop.api.deps import get_server, sign_token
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
    if row.disabled:
        raise MossworkError(ErrorCode.USER_DISABLED, "user disabled")
    secret = server.services.secret_repo.get("jwt")
    if secret is None:
        raise MossworkError(ErrorCode.INTERNAL_ERROR, "jwt secret missing")
    ttl = server.services.config.access_token_ttl_seconds
    token = sign_token(secret, sub=row.id, uname=row.username, role=row.role, ttl_seconds=ttl)
    user = server.user_manager.get_by_id(row.id)
    payload = _user_json(user, locale=row.locale)
    payload["phone"] = _mask_phone(row.phone)
    return {
        "access_token": token,
        "token_type": "Bearer",
        "expires_in": ttl,
        "user": payload,
        "pending_vouchers_count": _promo(server).pending_count(row.id),
    }


@router.get("/phone/handoff", summary="Exchange a one-time claim handoff token")
async def consume_handoff(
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
