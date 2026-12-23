import base64
import io
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from PIL import Image
from starlette.requests import Request
from starlette.responses import FileResponse, Response

from octop.api import download_guard as dg
from octop.api.routers import auth


def test_image_is_raster_with_five_characters():
    answer, url = dg.image_challenge()
    assert len(answer) == 5
    data = base64.b64decode(url.removeprefix("data:image/png;base64,"), validate=True)
    assert Image.open(io.BytesIO(data)).format == "PNG"


def test_credential_binding_expiry_and_atomic_redemption(monkeypatch):
    now = 1000
    monkeypatch.setattr(dg, "time", SimpleNamespace(monotonic=lambda: now))
    guard = dg.DownloadGuard(1)
    grant = dg.Grant("session", "windows", "1", "image")
    ticket = guard.issue(guard.tickets, grant)
    for session, target in (
        ("other", ("windows", "1")),
        ("session", ("macos", "1")),
        ("session", ("windows", "2")),
    ):
        with pytest.raises(HTTPException) as err:
            guard.consume(guard.tickets, ticket, session, target=target)
        assert err.value.status_code == 403

    def redeem(_):
        try:
            return guard.consume(guard.tickets, ticket, "session", target=("windows", "1")) == grant
        except HTTPException:
            return False

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert sum(pool.map(redeem, range(4))) == 1
    ticket = guard.issue(guard.tickets, grant)
    now += 120
    with pytest.raises(HTTPException):
        guard.consume(guard.tickets, ticket, "session")


def request_for(session, ip="127.0.0.1"):
    return Request(
        {
            "type": "http",
            "client": (ip, 123),
            "headers": [(b"cookie", f"{dg.COOKIE}={session}".encode())],
        }
    )


@pytest.mark.parametrize("stage", ["challenge", "verify", "download"])
def test_limits_session_and_ip_separately(monkeypatch, stage):
    monkeypatch.setitem(dg.LIMITS, stage, (2, 4))
    guard = dg.DownloadGuard(1)
    for sid in ["a", "a", "b", "c"]:
        guard.throttle(stage, request_for(sid * 43))
    for ip, sid in [("127.0.0.2", "a"), ("127.0.0.1", "d")]:
        with pytest.raises(HTTPException) as err:
            guard.throttle(stage, request_for(sid * 43, ip))
        assert err.value.status_code == 429
        assert int(err.value.headers["Retry-After"]) > 0


async def test_concurrent_transfer_limit_releases_on_disconnect(monkeypatch):
    guard = dg.DownloadGuard(1)
    response = dg.InstallerResponse("test.exe")
    response.guard = guard

    async def disconnect(*args):
        assert not guard.transfers.acquire(blocking=False)
        raise OSError("disconnected")

    monkeypatch.setattr(FileResponse, "__call__", disconnect)
    guard.transfers.acquire()
    with pytest.raises(HTTPException) as err:
        await response({}, None, None)
    assert err.value.status_code == 429
    guard.transfers.release()
    with pytest.raises(OSError):
        await response({}, None, None)
    assert guard.transfers.acquire(blocking=False)


async def test_external_verification_failure_consumes_challenge(monkeypatch):
    session = "s" * 43
    guard = dg.DownloadGuard(1)
    grant = dg.Grant(session, "macos", auth.__version__, "turnstile")
    challenge = guard.issue(guard.challenges, grant)
    req = request_for(session)
    server = SimpleNamespace(services=SimpleNamespace(settings_repo=None, secret_repo=None))
    monkeypatch.setattr(
        auth, "load_effective", lambda *_: SimpleNamespace(slug="turnstile", site_key="test")
    )
    verify = AsyncMock(side_effect=dg.denied())
    monkeypatch.setattr(auth, "ensure_captcha", verify)
    body = auth.DownloadVerifyBody(challenge_id=challenge, captcha_token="dummy")
    for _ in range(2):
        with pytest.raises(HTTPException):
            await auth.verify_download(body, req, Response(), guard, server)
    assert verify.await_count == 1
    assert not guard.tickets.entries


async def test_image_failure_consumes_challenge():
    session = "s" * 43
    guard = dg.DownloadGuard(1)
    grant = dg.Grant(session, "macos", auth.__version__, "image", "AB234")
    challenge = guard.issue(guard.challenges, grant)
    for token in ["wrong", "AB234"]:
        with pytest.raises(HTTPException):
            await auth.verify_download(
                auth.DownloadVerifyBody(challenge_id=challenge, captcha_token=token),
                request_for(session),
                Response(),
                guard,
                None,
            )
    assert not guard.tickets.entries
