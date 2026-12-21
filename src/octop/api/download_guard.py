from __future__ import annotations

import base64
import io
import math
import re
import secrets
import time
from collections import OrderedDict
from dataclasses import dataclass
from threading import BoundedSemaphore, Lock
from typing import Literal

from fastapi import HTTPException, Request
from fastapi.responses import FileResponse
from PIL import Image, ImageDraw, ImageFont
from starlette.types import Receive, Scope, Send

from octop.api.common.client_ip import resolve_client_ip

COOKIE = "mosswork_download_session"
BASE = "/api/auth/client-downloads"
LIMITS = {"challenge": (12, 120), "verify": (12, 120), "download": (8, 120)}
Platform = Literal["windows", "macos"]


def limited(retry: int) -> HTTPException:
    return HTTPException(
        429,
        "Download limit reached",
        headers={"Retry-After": str(retry), "Cache-Control": "no-store"},
    )


def denied() -> HTTPException:
    return HTTPException(
        403, "Download verification required", headers={"Cache-Control": "no-store"}
    )


@dataclass(frozen=True)
class Grant:
    session: str
    platform: Platform
    version: str
    provider: str
    answer: str | None = None


class ExpiringEntries[T]:
    def __init__(self, ttl: int) -> None:
        self.ttl = ttl
        self.entries: OrderedDict[str, tuple[float, T]] = OrderedDict()

    def prune(self, now: float) -> None:
        while self.entries and next(iter(self.entries.values()))[0] <= now:
            self.entries.popitem(last=False)

    def put(self, key: str, value: T, now: float) -> None:
        self.prune(now)
        if len(self.entries) >= 16384:
            raise limited(60)
        self.entries[key] = (now + self.ttl, value)


class DownloadGuard:
    def __init__(self, concurrency: int) -> None:
        self.lock = Lock()
        self.challenges = ExpiringEntries[Grant](180)
        self.tickets = ExpiringEntries[Grant](120)
        self.rates = ExpiringEntries[int](60)
        self.transfers = BoundedSemaphore(concurrency)

    def throttle(self, stage: str, request: Request) -> str:
        session = request.cookies.get(COOKIE, "")
        if not re.fullmatch(r"[A-Za-z0-9_-]{43}", session):
            session = secrets.token_urlsafe(32)
        session_limit, ip_limit = LIMITS[stage]
        keys = [
            (f"{stage}:ip:{resolve_client_ip(request)}", ip_limit),
            (f"{stage}:sid:{session}", session_limit),
        ]
        with self.lock:
            now = time.monotonic()
            self.rates.prune(now)
            for key, limit in keys:
                bucket = self.rates.entries.get(key)
                if bucket is None:
                    self.rates.put(key, 1, now)
                    continue
                expiry, used = bucket
                if used >= limit:
                    raise limited(max(1, math.ceil(expiry - now)))
                self.rates.entries[key] = (expiry, used + 1)
        return session

    def issue(self, store: ExpiringEntries[Grant], grant: Grant) -> str:
        token = secrets.token_urlsafe(32)
        with self.lock:
            store.put(token, grant, time.monotonic())
        return token

    def consume(
        self,
        store: ExpiringEntries[Grant],
        token: str,
        session: str,
        *,
        target: tuple[str, str] | None = None,
    ) -> Grant:
        with self.lock:
            store.prune(time.monotonic())
            entry = store.entries.get(token)
            if entry is None or entry[1].session != session:
                raise denied()
            grant = entry[1]
            if target is not None and target != (grant.platform, grant.version):
                raise denied()
            del store.entries[token]
            return grant


async def get_guard(request: Request) -> DownloadGuard:
    state = request.app.state
    if not hasattr(state, "download_guard"):
        state.download_guard = DownloadGuard(
            state.mosswork_server.services.config.download_concurrency
        )
    return state.download_guard


def image_challenge() -> tuple[str, str]:
    answer = "".join(secrets.choice("23456789ABCDEFGHJKMNPQRSTUVWXYZ") for _ in range(5))
    image = Image.new("RGB", (168, 56), "#f7f5ed")
    draw = ImageDraw.Draw(image)
    for _ in range(9):
        draw.line(
            (
                secrets.randbelow(168),
                secrets.randbelow(56),
                secrets.randbelow(168),
                secrets.randbelow(56),
            ),
            fill="#b0b4ad",
        )
    # Resize the bundled bitmap font as well on hosts with older Pillow.
    for index, char in enumerate(answer):
        glyph = Image.new("L", (12, 14))
        ImageDraw.Draw(glyph).text((1, 0), char, font=ImageFont.load_default(), fill=255)
        mask = glyph.resize((30, 36), Image.Resampling.BICUBIC).rotate(
            secrets.randbelow(27) - 13, resample=Image.Resampling.BICUBIC
        )
        image.paste("#232c40", (8 + index * 30, 8 + secrets.randbelow(7)), mask)
    data = io.BytesIO()
    image.save(data, format="PNG")
    return answer, "data:image/png;base64," + base64.b64encode(data.getvalue()).decode("ascii")


class InstallerResponse(FileResponse):
    guard: DownloadGuard

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if not self.guard.transfers.acquire(blocking=False):
            raise limited(5)
        try:
            await super().__call__(scope, receive, send)
        finally:
            self.guard.transfers.release()
