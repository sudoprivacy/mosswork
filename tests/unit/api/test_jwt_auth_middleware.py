"""Unit tests for JWT auth middleware."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from tests.support.app import ensure_control_plane_bound, write_mosswork_config
from tests.support.auth import bearer, bootstrap_admin, login

from octop.api.app import build_app
from octop.api.deps import (
    ACCESS_TOKEN_RESPONSE_HEADER,
    decode_token,
    is_jwt_exempt_path,
    maybe_sliding_renew_token,
    sign_token,
)
from octop.infra.server import MossworkServer


def test_exempt_paths() -> None:
    assert is_jwt_exempt_path("/api/health")
    assert is_jwt_exempt_path("/api/health/")
    assert is_jwt_exempt_path("/api/setup/status")
    assert is_jwt_exempt_path("/api/auth/login")
    assert is_jwt_exempt_path("/api/auth/captcha")
    assert is_jwt_exempt_path("/api/auth/client-downloads")
    assert is_jwt_exempt_path("/api/auth/oidc/status")
    assert is_jwt_exempt_path("/api/auth/oidc/start")
    assert is_jwt_exempt_path("/api/auth/oidc/callback")
    assert is_jwt_exempt_path("/api/auth/oidc/exchange")
    assert is_jwt_exempt_path("/api/auth/oauth/status")
    assert is_jwt_exempt_path("/api/auth/oauth/start")
    assert is_jwt_exempt_path("/api/auth/oauth/callback")
    assert is_jwt_exempt_path("/api/auth/oauth/exchange")
    assert is_jwt_exempt_path("/api/auth/invite/validate")
    assert is_jwt_exempt_path("/api/auth/invite/redeem")
    assert is_jwt_exempt_path("/api/docs")
    assert is_jwt_exempt_path("/api/openapi.json")
    assert not is_jwt_exempt_path("/api/auth/oidc/config")
    assert not is_jwt_exempt_path("/api/auth/oauth/providers/feishu")
    assert not is_jwt_exempt_path("/api/auth/oauth/bind/start")
    assert not is_jwt_exempt_path("/api/users/invites")
    assert not is_jwt_exempt_path("/api/auth/oidc/config/test")
    assert not is_jwt_exempt_path("/api/auth/me")
    assert not is_jwt_exempt_path("/api/agents")


@pytest.fixture
async def client(tmp_path: Path, request, monkeypatch):
    monkeypatch.delenv("MOSSWORK_COMPANY_URL", raising=False)
    if source := getattr(request, "param", None):
        write_mosswork_config(tmp_path, enterprise_release_source=source)
        monkeypatch.setenv("MOSSWORK_COMPANY_URL", "https://company.example.test/")
    srv = MossworkServer(home=tmp_path)
    await srv.start()
    await ensure_control_plane_bound(srv)
    app = build_app(srv)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as c:
        yield c, srv, tmp_path
    await srv.stop()


async def test_middleware_blocks_unauthenticated_api(client) -> None:
    c, _srv, home = client
    await bootstrap_admin(c, home)
    r = await c.get("/api/agents")
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "AUTH_FAILED"


async def test_middleware_allows_login_without_token(client) -> None:
    c, _srv, home = client
    await bootstrap_admin(c, home)
    r = await c.post("/api/auth/login", json={"username": "admin", "password": "TestPass12"})
    assert r.status_code == 200


@pytest.mark.parametrize(
    ("client", "version"), [(None, "0.0.11"), ("private releases", "0.0.5b1")], indirect=["client"]
)
async def test_public_client_downloads_match_running_server(client, monkeypatch, version) -> None:
    from octop.api.routers import auth

    c, _srv, home = client
    await bootstrap_admin(c, home)
    monkeypatch.setattr(auth, "__version__", version)
    source = home / _srv.services.config.enterprise_release_source
    source.mkdir()
    windows = source / f"mosswork-company-windows-amd64-{version}.exe"
    macos = source / f"mosswork-company-macos-arm64-{version}.dmg"
    windows.write_bytes(b"windows installer")
    macos.write_bytes(b"macos installer")
    for path in (windows, macos):
        path.with_name(path.name.replace(version, "0.0.12")).write_bytes(b"newer installer")
    response = await c.get("/api/auth/client-downloads")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    links = response.json()
    assert links["version"] == version
    assert links["configured"] == (version == "0.0.5b1")
    for platform, path in (("windows", windows), ("macos", macos)):
        url = links[f"{platform}_url"]
        assert url == f"/api/auth/client-downloads/{platform}?version={version}"
        assert (await c.get(url)).status_code == 403
        monkeypatch.setattr(
            auth.dg, "image_challenge", lambda: ("AB234", "data:image/png;base64,test")
        )
        challenge = await c.post(
            "/api/auth/client-downloads/challenge", json={"platform": platform, "version": version}
        )
        assert challenge.status_code == 200
        assert challenge.json()["captcha"] == {"provider": "image"}
        assert "HttpOnly" in challenge.headers["set-cookie"]
        verify = await c.post(
            "/api/auth/client-downloads/verify",
            json={"challenge_id": challenge.json()["challenge_id"], "captcha_token": "ab234"},
        )
        assert verify.status_code == 200
        download = await c.get(verify.json()["url"])
        assert download.status_code == 200
        from octop.infra.setup.desktop_release import installer_download_name

        origin = "https://company.example.test" if links["configured"] else ""
        assert (
            installer_download_name(origin, path.suffix) in download.headers["content-disposition"]
        )
        assert download.content == path.read_bytes()
        assert (await c.get(url.replace(version, "0.0.12"))).status_code == 404

    macos.unlink()
    assert (await c.get(links["macos_url"])).status_code == 403
    assert (await c.get("/api/auth/client-downloads")).status_code == 404
    monkeypatch.setattr(auth, "__version__", "0.0.12")
    assert (await c.get(links["windows_url"])).status_code == 404


async def test_middleware_allows_api_docs_without_token(tmp_path: Path) -> None:
    write_mosswork_config(tmp_path, enable_api_docs=True)
    srv = MossworkServer(home=tmp_path)
    await srv.start()
    await ensure_control_plane_bound(srv)
    app = build_app(srv)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as c:
            await bootstrap_admin(c, tmp_path)
            r = await c.get("/api/docs")
            assert r.status_code == 200
            spec = await c.get("/api/openapi.json")
            assert spec.status_code == 200
    finally:
        await srv.stop()


async def test_fresh_token_does_not_sliding_renew(client) -> None:
    c, _srv, home = client
    await bootstrap_admin(c, home)
    token = await login(c)
    r = await c.get("/api/auth/me", headers=bearer(token))
    assert r.status_code == 200
    assert ACCESS_TOKEN_RESPONSE_HEADER not in r.headers


async def test_near_expiry_token_gets_sliding_renew(client) -> None:
    c, srv, home = client
    await bootstrap_admin(c, home)
    assert srv.user_manager is not None
    assert srv.services is not None
    user = srv.user_manager.get("admin")
    assert user is not None
    secret = srv.services.secret_repo.get("jwt")
    assert secret is not None
    # Remaining life (~60s) is far below default TTL/3 (~8h) → renew.
    short = sign_token(
        secret,
        sub=user.id,
        uname=user.username,
        role=user.role,
        ttl_seconds=60,
    )
    r = await c.get("/api/auth/me", headers=bearer(short))
    assert r.status_code == 200
    renewed = r.headers.get(ACCESS_TOKEN_RESPONSE_HEADER)
    assert renewed
    assert renewed != short
    payload = decode_token(secret, renewed)
    assert payload["sid"] == decode_token(secret, short)["sid"]
    assert int(payload["exp"]) - int(payload["iat"]) == srv.services.config.access_token_ttl_seconds


async def test_maybe_sliding_renew_helper_threshold(client) -> None:
    _c, srv, home = client
    await bootstrap_admin(_c, home)
    assert srv.user_manager is not None
    assert srv.services is not None
    user = srv.user_manager.get("admin")
    assert user is not None
    secret = srv.services.secret_repo.get("jwt")
    assert secret is not None
    ttl = srv.services.config.access_token_ttl_seconds
    fresh = sign_token(secret, sub=user.id, uname=user.username, role=user.role, ttl_seconds=ttl)
    assert maybe_sliding_renew_token(srv, fresh, user) is None
    short = sign_token(secret, sub=user.id, uname=user.username, role=user.role, ttl_seconds=60)
    renewed = maybe_sliding_renew_token(srv, short, user)
    assert renewed is not None
    assert renewed != short


@pytest.mark.parametrize("role", ["admin", "user"])
@pytest.mark.parametrize("legacy", [False, True])
async def test_logout_revokes_main_api_and_renewed_session(client, role, legacy) -> None:
    import jwt

    from octop.api.deps import resolve_user_from_token
    from octop.infra.auth.tokens import session_id
    from octop.infra.errors import MossworkError

    c, srv, home = client
    await bootstrap_admin(c, home)
    if role == "user":
        await srv.user_manager.create(username="employee", password="TestPass12", role=role)
    user = srv.user_manager.get("admin" if role == "admin" else "employee")
    secret = srv.services.secret_repo.get("jwt")
    short = sign_token(secret, sub=user.id, uname=user.username, role=role, ttl_seconds=60)
    if legacy:
        claims = decode_token(secret, short)
        claims.pop("sid")
        claims["sub"] = str(user.id)
        short = jwt.encode(claims, secret, algorithm="HS256")
    renewed = (await c.get("/api/auth/me", headers=bearer(short))).headers[
        ACCESS_TOKEN_RESPONSE_HEADER
    ]
    other_session = await login(c, username=user.username)

    response = await c.post("/api/auth/logout", headers=bearer(short))
    assert response.status_code == 204
    assert ACCESS_TOKEN_RESPONSE_HEADER not in response.headers
    for token in (short, renewed):
        assert (await c.get("/api/auth/me", headers=bearer(token))).status_code == 401
        with pytest.raises(MossworkError):
            resolve_user_from_token(srv, token)
    assert (await c.get("/api/auth/me", headers=bearer(other_session))).status_code == 200
    session = session_id(short, decode_token(secret, short))
    with srv.services.db.connect() as conn:
        expires = conn.execute(
            "SELECT expires_at FROM communication_revoked_sessions WHERE session_id=?", (session,)
        ).fetchone()["expires_at"]
    assert expires >= decode_token(secret, renewed)["exp"]
