"""Credential-free HTTP for public page reads. DNS is pinned on every hop."""

from __future__ import annotations

import asyncio
import base64
import json
import re
from contextlib import aclosing
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from octop.infra.browser.public_dashboard import Dashboard
from octop.infra.utils.ssrf_guard import (
    UnsafeOutboundUrl,
    is_private_or_local_host,
    pinned_https_transport,
)

_MAX_BODY = 8 * 1024 * 1024
_MAX_TOTAL = 40 * 1024 * 1024
_PUBLIC_DASHBOARD = re.compile(r"(?P<prefix>.*/)public-dashboards/(?P<key>[\w-]+)/?$")
_RESPONSE_HEADERS = frozenset(
    {
        "content-type",
        "location",
        "content-security-policy",
        "access-control-allow-origin",
        "cross-origin-resource-policy",
        "x-content-type-options",
        "x-frame-options",
    }
)


class PageError(Exception):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def public_url(raw: str) -> httpx.URL:
    if not raw or len(raw) > 8192 or "\\" in raw or any(ord(c) < 32 for c in raw):
        raise PageError("blocked")
    try:
        url = httpx.URL(raw)
    except httpx.InvalidURL:
        raise PageError("blocked") from None
    if (
        url.scheme not in {"http", "https"}
        or not url.host
        or url.userinfo
        or url.port is not None
        or "%" in url.host
        or url.host.endswith(".")
        or is_private_or_local_host(url.host)
    ):
        raise PageError("blocked")
    return url


def _redirect(url: httpx.URL, response: httpx.Response) -> httpx.URL:
    try:
        return public_url(str(url.join(response.headers["location"])))
    except (ValueError, httpx.InvalidURL):
        raise PageError("blocked") from None


def _public_query(page: httpx.URL, url: httpx.URL, body: str) -> bool:
    """Only permit the dashboard's own anonymous panel read, never arbitrary POST."""
    match = _PUBLIC_DASHBOARD.fullmatch(page.path)
    if not match or url.scheme != "https" or url.netloc != page.netloc or page.scheme != url.scheme:
        return False
    root = match["prefix"] + "api/public/dashboards/" + match["key"]
    if not re.fullmatch(re.escape(root) + r"/panels/[0-9]+/query", url.raw_path.decode("ascii")):
        return False
    if not body or len(body) > 16384:
        return False
    try:
        query = json.loads(body)
    except (ValueError, RecursionError):
        return False
    if not isinstance(query, dict) or set(query) - {
        "timeRange",
        "intervalMs",
        "maxDataPoints",
        "queryCachingTTL",
    }:
        return False
    window = query.get("timeRange")
    ttl = query.get("queryCachingTTL", 0)
    return (
        isinstance(window, dict)
        and not set(window) - {"from", "to", "timezone"}
        and type(ttl) is int
        and 0 <= ttl <= 2**31
        and isinstance(window.get("timezone", "UTC"), str)
        and re.fullmatch(r"[A-Za-z0-9_+\-/]{1,64}", window.get("timezone", "UTC")) is not None
        and all(
            isinstance(window.get(k), str) and re.fullmatch(r"\d{1,13}", window[k])
            for k in ("from", "to")
        )
        and int(window["from"]) < int(window["to"])
        and all(
            type(query.get(k)) is int and 0 < query[k] <= 2**31
            for k in ("intervalMs", "maxDataPoints")
        )
    )


class PublicPage:
    def __init__(self, url: str) -> None:
        self.url = public_url(url)
        self.remaining = _MAX_TOTAL
        self.requests = 0
        self._slots = asyncio.Semaphore(8)
        self._initial: httpx.Response | None = None
        self.dashboard: Dashboard | None = None
        self._queries: dict[str, tuple[httpx.URL, dict[str, Any]]] = {}

    async def request(self, url: httpx.URL, method: str = "GET", body: str = "") -> httpx.Response:
        self.requests += 1
        if self.requests > 256 or self.remaining <= 0:
            raise PageError("limit")
        if method != "GET" and not (
            method == "POST"
            and _public_query(self.url, url, body)
            and self.dashboard is not None
            and url.path.split("/")[-2] in self.dashboard.panels
        ):
            raise PageError("blocked")
        headers = {"accept-encoding": "identity", "user-agent": "Mozilla/5.0 mosswork"}
        if method == "POST":
            headers["content-type"] = "application/json"
        # Use the same normalized host for DNS validation, TLS SNI and the connection.
        host = url.raw_host.decode("ascii")
        origin = f"https://[{host}]" if ":" in host else f"https://{host}"
        try:
            async with self._slots, asyncio.timeout(15):
                transport = await pinned_https_transport(origin)
                # Direct transport avoids client cookie handling and URL-bearing INFO logs.
                request = httpx.Request(
                    method,
                    url,
                    headers=headers,
                    content=body.encode() if method == "POST" else None,
                )
                async with (
                    transport,
                    aclosing(await transport.handle_async_request(request)) as response,
                ):
                    if response.headers.get("content-encoding", "identity").lower() != "identity":
                        raise PageError("unavailable")
                    data = bytearray()
                    async for chunk in response.aiter_raw(65536):
                        self.remaining -= len(chunk)
                        if self.remaining < 0 or len(data) + len(chunk) > _MAX_BODY:
                            raise PageError("limit")
                        data.extend(chunk)
                    return httpx.Response(
                        response.status_code,
                        headers={
                            k: v for k, v in response.headers.items() if k in _RESPONSE_HEADERS
                        },
                        content=bytes(data),
                        request=request,
                    )
        except UnsafeOutboundUrl:
            raise PageError("blocked") from None
        except (httpx.HTTPError, ValueError, httpx.InvalidURL, OSError, TimeoutError):
            raise PageError("unavailable") from None

    async def document(self) -> httpx.Response:
        for _ in range(6):
            response = await self.request(self.url)
            if not response.has_redirect_location:
                if response.status_code in (401, 403):
                    raise PageError("authorization")
                if not response.is_success:
                    raise PageError("unavailable")
                self._initial = response
                if _PUBLIC_DASHBOARD.fullmatch(self.url.path):
                    self.dashboard = Dashboard()
                return response
            self.url = _redirect(self.url, response)
        raise PageError("limit")

    async def resource(self, request: dict[str, Any]) -> dict[str, Any]:
        """Browser IPC. No model-provided headers, session cookies or service credentials."""
        url = public_url(request["url"])
        if (
            self._initial is not None
            and request["method"] == "GET"
            and url.copy_with(fragment=None) == self.url.copy_with(fragment=None)
        ):
            response, self._initial = self._initial, None
        else:
            response = await self.request(url, request["method"], request.get("body", ""))
        if response.has_redirect_location:
            if request["method"] != "GET":
                raise PageError("blocked")
            response.headers["location"] = str(_redirect(url, response))
        if (
            self.dashboard is not None
            and response.is_success
            and url.netloc == self.url.netloc
            and url.scheme == self.url.scheme
        ):
            match = _PUBLIC_DASHBOARD.fullmatch(self.url.path)
            assert match
            root = match["prefix"] + "api/public/dashboards/" + match["key"]
            try:
                if request["method"] == "POST":
                    panel = url.path.split("/")[-2]
                    query = json.loads(request["body"])
                    self.dashboard.record(panel, response.content, query["timeRange"])
                    self._queries[panel] = (url, query)
                elif url.path == root:
                    self.dashboard.metadata(response.content)
            except (
                KeyError,
                TypeError,
                ValueError,
                AttributeError,
                IndexError,
                OverflowError,
                RecursionError,
            ):
                raise PageError("incomplete") from None
        return {
            "status": response.status_code,
            "headers": dict(response.headers),
            "data": base64.b64encode(response.content).decode("ascii"),
        }

    async def day_to_date(self, zone: ZoneInfo, days: int) -> list[Dashboard]:
        """Repeat only panel reads seen on a time-selectable public dashboard."""
        if not self.dashboard or not self.dashboard.time_selection:
            raise PageError("stale")
        if not self.dashboard.complete or self._queries.keys() != self.dashboard.panels.keys():
            raise PageError("incomplete")
        now = datetime.now(zone)
        reports = []
        for offset in range(days):
            end = now - timedelta(days=offset)
            start = end.replace(hour=0, minute=0, second=0, microsecond=0)
            window = {
                "from": str(int(start.timestamp() * 1000)),
                "to": str(int(end.timestamp() * 1000)),
                "timezone": zone.key,
            }
            report = Dashboard(panels=self.dashboard.panels, fetched=now, time_selection=True)
            for panel, (url, query) in self._queries.items():
                payload = json.dumps({**query, "timeRange": window})
                result = await self.request(url, "POST", payload)
                if result.status_code in (401, 403):
                    raise PageError("authorization")
                if not result.is_success:
                    raise PageError("unavailable")
                report.record(panel, result.content, window)
            if not report.complete:
                raise PageError("incomplete")
            reports.append(report)
        return reports
