"""Serve the existing Prometheus UI with a per-user Mosswork grant."""

from __future__ import annotations

import hmac
import os
import re
import secrets
import time
from typing import Any
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse

from octop.api.common.reads import management_read
from octop.api.deps import (
    _decode,
    extract_raw_token,
    get_server,
    require_permission,
    resolve_active_local_session,
)
from octop.infra.auth.tokens import InvalidToken, decode_token, session_id, sign_token
from octop.infra.errors import MossworkError
from octop.infra.users.identity import User
from octop.infra.users.permissions import MONITORING_VIEW, user_has_permission

router = APIRouter()
_COOKIE = "mosswork_monitoring"
_PREFIX = "/monitoring"
_NO_STORE = {"Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer"}
_VIEWS = {"query", "targets", "alerts"}
_QUERIES = {"api/v1/query", "api/v1/query_range", "api/v1/parse_query", "api/v1/format_query"}
_READS = (
    _VIEWS
    | _QUERIES
    | {
        "api/v1/alerts",
        "api/v1/labels",
        "api/v1/rules",
        "api/v1/series",
        "api/v1/status/buildinfo",
        "api/v1/status/flags",
        "api/v1/targets",
        "favicon.svg",
    }
)
_ASSET = re.compile(r"assets/[A-Za-z0-9_.-]+")
_LABEL = re.compile(r"api/v1/label/[A-Za-z_:][A-Za-z0-9_:]*/values")
_HOME_QUERY = urlencode(
    {
        "g0.expr": "100 * merlion_srt_footprint_bytes / merlion_host_memory_bytes",
        "g0.tab": "graph",
        "g0.range_input": "6h",
        "g1.expr": "merlion_srt_workers",
        "g1.tab": "graph",
        "g1.range_input": "6h",
        "g2.expr": "merlion_host_memory_pressure_level",
        "g2.tab": "graph",
        "g2.range_input": "6h",
    }
)


def _key(server: Any) -> bytes:
    secret = server.services.secret_repo.get("jwt")
    if not secret:
        raise HTTPException(503, "Monitoring authentication unavailable")
    return hmac.digest(secret, b"mosswork/monitoring-session/v1", "sha256")


def _grant(server: Any, raw: str, user: User) -> tuple[str, int]:
    original = _decode(server, raw)
    ttl = min(1200, int(original["exp"]) - int(time.time()))
    if ttl <= 0:
        raise HTTPException(401, "Mosswork session expired")
    return sign_token(
        _key(server),
        sub=user.id,
        uname=user.username,
        role=MONITORING_VIEW,
        ttl_seconds=ttl,
        sid=session_id(raw, original),
    ), ttl


def _viewer(server: Any, cookie: str) -> User:
    claims = decode_token(_key(server), cookie)
    return resolve_active_local_session(server, claims["sid"], claims["sub"])


@router.post("/api/monitoring/session", status_code=204, include_in_schema=False)
async def start_session(
    request: Request,
    server: Any = Depends(get_server),
    user: User = Depends(require_permission(MONITORING_VIEW)),
) -> Response:
    raw = extract_raw_token(authorization=request.headers.get("authorization"))
    if not raw:
        raise HTTPException(401, "Mosswork session required")
    token, ttl = await management_read(server, _grant, server, raw, user)
    response = Response(status_code=204, headers=_NO_STORE)
    response.set_cookie(
        _COOKIE, token, max_age=ttl, path=_PREFIX, secure=True, httponly=True, samesite="strict"
    )
    return response


def _sign_in() -> HTMLResponse:
    nonce = secrets.token_urlsafe(20)
    return HTMLResponse(
        f"""<!doctype html><html lang="en"><meta charset="UTF-8">
<title>Mosswork · Monitoring</title>
<p id="status">Opening monitoring…</p><a id="login" href="/login">Sign in to Mosswork</a>
<script nonce="{nonce}">
const next = location.pathname + location.search;
const login = document.querySelector('#login');
login.href = '/login?return_to=' + encodeURIComponent(next);
const token = localStorage.getItem('auth_token') || sessionStorage.getItem('auth_token');
if (token) {{
  fetch('/api/monitoring/session', {{method: 'POST', headers: {{Authorization: 'Bearer ' + token}}}})
    .then(response => {{
      if (response.ok) location.reload();
      else if (response.status === 401) location.replace(login.href);
      else document.querySelector('#status').textContent = response.status === 403
        ? 'Ask your administrator for View monitoring permission.' : 'Monitoring is unavailable.';
    }})
    .catch(() => document.querySelector('#status').textContent = 'Monitoring is unavailable.');
}} else location.replace(login.href);
</script></html>""",
        headers={
            **_NO_STORE,
            "Content-Security-Policy": (
                f"default-src 'none'; script-src 'nonce-{nonce}'; connect-src 'self'; frame-ancestors 'none'"
            ),
        },
    )


@router.get(_PREFIX, include_in_schema=False)
@router.get(_PREFIX + "/", include_in_schema=False)
async def monitoring_home() -> RedirectResponse:
    return RedirectResponse(f"{_PREFIX}/query?{_HOME_QUERY}", headers=_NO_STORE)


@router.api_route(_PREFIX + "/{path:path}", methods=["GET", "POST"], include_in_schema=False)
async def proxy_monitoring(
    path: str, request: Request, server: Any = Depends(get_server)
) -> Response:
    if not (path in _READS or _ASSET.fullmatch(path) or _LABEL.fullmatch(path)):
        raise HTTPException(404)
    if request.method == "POST" and path not in _QUERIES:
        raise HTTPException(405)
    cookie = request.cookies.get(_COOKIE)
    viewer = None
    if cookie:
        try:
            viewer = await management_read(server, _viewer, server, cookie)
        except InvalidToken:
            pass
        except MossworkError as exc:
            if exc.status >= 500:
                raise
    if viewer is None:
        if path in _VIEWS:
            return _sign_in()
        return Response(status_code=401, headers=_NO_STORE)
    if not user_has_permission(viewer, MONITORING_VIEW):
        return Response("Monitoring permission required", status_code=403, headers=_NO_STORE)

    origin = httpx.URL(os.environ["MOSSWORK_MONITORING_PROMETHEUS_URL"])
    if origin.scheme not in {"http", "https"} or not origin.host or origin.userinfo:
        raise HTTPException(503, "Monitoring origin is invalid")
    url = origin.copy_with(path="/" + path, query=request.scope["query_string"], fragment=None)
    upstream_headers = {}
    body = bytearray()
    if request.method == "POST":
        if (
            request.headers.get("content-type", "").split(";", 1)[0]
            != "application/x-www-form-urlencoded"
        ):
            raise HTTPException(415)
        upstream_headers["Content-Type"] = "application/x-www-form-urlencoded"
        async for chunk in request.stream():
            if len(body) + len(chunk) > 65_536:
                raise HTTPException(413)
            body.extend(chunk)
    try:
        async with httpx.AsyncClient(timeout=15, trust_env=False) as client:
            upstream = await client.request(
                request.method, url, headers=upstream_headers, content=bytes(body)
            )
    except httpx.RequestError as exc:
        raise HTTPException(502, "Prometheus is unavailable") from exc
    if upstream.is_redirect:
        raise HTTPException(502, "Unexpected Prometheus redirect")
    headers = {**_NO_STORE, "X-Content-Type-Options": "nosniff"}
    if content_type := upstream.headers.get("content-type"):
        headers["Content-Type"] = content_type
    return Response(upstream.content, status_code=upstream.status_code, headers=headers)
