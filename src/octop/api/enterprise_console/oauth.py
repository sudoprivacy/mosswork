"""OAuth authorization-code grant for one registered internal console."""

import base64
import hashlib
import json
import os
import re
import secrets
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlsplit

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel

from octop.api.deps import _decode, current_user, get_server
from octop.config import enterprise_origin
from octop.infra.auth.tokens import session_id
from octop.infra.users.identity import User
from octop.infra.utils.asyncio import offload

router = APIRouter(include_in_schema=False)
basic = HTTPBasic()
CLIENT = "moss-enterprise"
SCOPE = "mosswork.identity"
NOSTORE = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}


def callback_url() -> str:
    uri = os.getenv("MOSSWORK_ENTERPRISE_CALLBACK", "")
    if not uri and os.getenv("MOSSWORK_ENTERPRISE_PUBLIC_PORT"):
        try:
            origin = enterprise_origin(
                os.getenv("MOSSWORK_ENTERPRISE_ORIGIN", ""),
                os.getenv("MOSSWORK_COMPANY_URL") or "http://localhost",
                os.environ["MOSSWORK_ENTERPRISE_PUBLIC_PORT"],
                os.getenv("MOSSWORK_ENTERPRISE_LAN_HOST", ""),
            )
        except ValueError as exc:
            raise HTTPException(503, "Enterprise callback is not configured") from exc
        uri = origin + "/auth/callback"
    parsed = urlsplit(uri)
    if (
        not parsed.hostname
        or parsed.query
        or parsed.fragment
        or parsed.username
        or parsed.path != "/auth/callback"
    ):
        raise HTTPException(503, "Enterprise callback is not configured")
    if parsed.scheme != "https" and not (
        parsed.scheme == "http"
        and parsed.hostname in {"localhost", "127.0.0.1", os.getenv("MOSSWORK_ENTERPRISE_LAN_HOST")}
    ):
        raise HTTPException(503)
    return uri


def digest(*parts: str) -> str:
    return hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode()).hexdigest()


class Authorization(BaseModel):
    response_type: str
    client_id: str
    scope: str
    redirect_uri: str
    state: str
    code_challenge: str
    code_challenge_method: str


def validate(params: Authorization) -> None:
    if not (
        params.client_id == CLIENT
        and params.scope == SCOPE
        and params.response_type == "code"
        and params.redirect_uri == callback_url()
        and params.code_challenge_method == "S256"
        and re.fullmatch(r"[a-zA-Z0-9_-]{43}", params.code_challenge)
        and re.fullmatch(r"[a-zA-Z0-9_-]{16,256}", params.state)
    ):
        raise HTTPException(400, "invalid_request")


@router.get("/enterprise-oauth/authorize")
async def authorize(params: Authorization = Depends()) -> FileResponse:
    validate(params)
    return FileResponse(
        Path(__file__).with_name("consent.html"),
        media_type="text/html",
        headers={
            **NOSTORE,
            "X-Frame-Options": "DENY",
            "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'",
        },
    )


@router.get("/enterprise-oauth/consent.js")
async def script() -> FileResponse:
    return FileResponse(
        Path(__file__).with_name("consent.js"), media_type="application/javascript", headers=NOSTORE
    )


@router.post("/api/enterprise-oauth/approve")
async def approve(
    body: Authorization,
    request: Request,
    user: User = Depends(current_user),
    server: Any = Depends(get_server),
) -> JSONResponse:
    validate(body)
    raw = request.headers.get("authorization", "")
    if not raw.startswith("Bearer "):
        raise HTTPException(401)
    claims = await offload(_decode, server, raw[7:])
    sid = session_id(raw[7:], claims)
    code = secrets.token_urlsafe(32)
    ledger = server.services.communication_identity_repo
    await offload(
        ledger.store_ticket,
        digest("enterprise/oauth-code", CLIENT, body.redirect_uri, body.code_challenge, code),
        user.id,
        sid,
        min(int(time.time()) + 90, claims["exp"]),
        claims["exp"],
    )
    return JSONResponse(
        {"location": body.redirect_uri + "?" + urlencode({"state": body.state, "code": code})},
        headers=NOSTORE,
    )


@router.post("/enterprise-oauth/token")
async def exchange(
    request: Request,
    credentials: HTTPBasicCredentials = Depends(basic),
    server: Any = Depends(get_server),
) -> JSONResponse:
    key = os.getenv("MOSSWORK_ENTERPRISE_OAUTH_SECRET", "")
    if (
        len(key) < 32
        or credentials.username != CLIENT
        or not secrets.compare_digest(credentials.password.encode(), key.encode())
    ):
        return JSONResponse({"error": "invalid_client"}, 401, headers=NOSTORE)
    form = await request.form()
    verifier = str(form.get("code_verifier", ""))
    if (
        form.get("grant_type") != "authorization_code"
        or form.get("redirect_uri") != callback_url()
        or not re.fullmatch(r"[a-zA-Z0-9._~-]{43,128}", verifier)
    ):
        return JSONResponse({"error": "invalid_grant"}, 400, headers=NOSTORE)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    )
    ledger = server.services.communication_identity_repo
    item = await offload(
        ledger.consume_ticket,
        digest(
            "enterprise/oauth-code", CLIENT, callback_url(), challenge, str(form.get("code", ""))
        ),
    )
    if not item or await offload(ledger.session_revoked, item["session_id"]):
        return JSONResponse({"error": "invalid_grant"}, 400, headers=NOSTORE)
    token = secrets.token_urlsafe(32)
    ttl = min(60, item["session_expires_at"] - int(time.time()))
    if ttl <= 0:
        return JSONResponse({"error": "invalid_grant"}, 400, headers=NOSTORE)
    await offload(
        ledger.store_ticket,
        digest("enterprise/oauth-profile", token),
        item["user_id"],
        item["session_id"],
        int(time.time()) + ttl,
        item["session_expires_at"],
    )
    return JSONResponse(
        {"access_token": token, "token_type": "Bearer", "expires_in": ttl, "scope": SCOPE},
        headers=NOSTORE,
    )


@router.get("/enterprise-oauth/userinfo")
async def profile(
    authorization: str = Header(default=""), server: Any = Depends(get_server)
) -> JSONResponse:
    if not authorization.startswith("Bearer "):
        raise HTTPException(401)
    ledger = server.services.communication_identity_repo
    item = await offload(
        ledger.consume_ticket, digest("enterprise/oauth-profile", authorization[7:])
    )
    if not item or await offload(ledger.session_revoked, item["session_id"]):
        raise HTTPException(401)
    row = await offload(server.services.user_repo.get, item["user_id"])
    if not row or row.disabled:
        raise HTTPException(403)
    return JSONResponse(
        {
            "moss_user_id": row.id,
            "session_ref": item["session_id"],
            "expires_at": item["session_expires_at"],
        },
        headers=NOSTORE,
    )
