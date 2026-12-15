"""HTTP 403 boundaries for external event accounts."""

from __future__ import annotations

import httpx
import pytest

from octop.infra.server import MossworkServer
from tests.support.app import mosswork_client
from tests.support.auth import TEST_PASSWORD, auth_header, bootstrap_admin, create_user


@pytest.mark.asyncio
async def test_external_event_user_cannot_open_server_admin_paths(
    env: tuple[httpx.AsyncClient, MossworkServer, dict[str, str]],
) -> None:
    client, server, admin_auth = env
    await create_user(
        client,
        admin_auth,
        username="event-guest",
        password=TEST_PASSWORD,
        role="user",
        permissions=[],
    )
    with server.services.db.transaction() as conn:
        conn.execute(
            "UPDATE users SET role = 'external_event_user' WHERE username = ?",
            ("event-guest",),
        )
    guest = await auth_header(client, username="event-guest", password=TEST_PASSWORD)
    for path in (
        "/api/filesystem/defaults",
        "/api/cron/jobs",
        "/api/connectors",
        "/api/workspace",
        "/api/admin/promos/campaigns",
    ):
        response = await client.get(path, headers=guest)
        assert response.status_code == 403, path
        assert response.json()["error"]["details"]["reason"] == "server_tool_denied"
    chat = await client.get("/api/agents", headers=guest)
    assert chat.status_code != 403


@pytest.mark.asyncio
@pytest.mark.parametrize("primary_role", ["alpha", "external_event_user"])
async def test_operator_role_snapshots_and_browser_bound_claim_login(
    tmp_mosswork_home, monkeypatch, primary_role
):
    async with mosswork_client(tmp_mosswork_home) as (client, server):
        await bootstrap_admin(client, tmp_mosswork_home)
        admin = await auth_header(client)
        alice = await _exercise_campaign_flow(client, server, admin, monkeypatch, primary_role)
    async with mosswork_client(tmp_mosswork_home) as (client, _server):
        assert (await client.get("/api/credentials", headers=alice)).status_code == 403
        assert (await client.get("/api/auth/me", headers=alice)).json()["permissions"] == []


async def _exercise_campaign_flow(client, server, admin, monkeypatch, primary_role):
    from urllib.parse import parse_qs, urlsplit

    from octop.infra.promos.service import PromoService

    monkeypatch.setenv("MOSSWORK_SMS_PROVIDER", "mock")
    monkeypatch.setenv("TURNSTILE_MOCK", "1")
    monkeypatch.setattr("octop.infra.auth.phone_sms.secrets.randbelow", lambda _: 314159)
    ops = await create_user(
        client,
        admin,
        username="campaign_operator",
        permissions=["promo_campaigns", "promo_roles", "credentials"],
    )
    roles = "/api/users/roles"
    for role in ("alpha", "beta"):
        response = await client.post(
            roles, headers=ops, json={"user_role_id": role, "user_role_name": role}
        )
        response.raise_for_status()
    assert (await client.get("/api/admin/sms-config", headers=ops)).status_code == 403
    assert (
        await client.patch(roles + "/user", headers=ops, json={"description": "x"})
    ).status_code == 403
    base = "/api/admin/promos"
    choices = (await client.get(base + "/grant-roles", headers=ops)).json()
    assert {r["value"] for r in choices} == {"external_event_user", "alpha", "beta"}
    created = await client.post(
        base + "/campaigns",
        headers=ops,
        json={
            "slug": "event",
            "name": "Event",
            "grant_role_id": primary_role,
            "status": "active",
        },
    )
    created.raise_for_status()
    cid = created.json()["id"]
    path = base + f"/campaigns/{cid}"

    async def batch(name):
        result = await client.post(
            path + "/vouchers/batch", json={"count": 1, "batch_no": name}, headers=ops
        )
        result.raise_for_status()
        return PromoService(server.services.db).export_rows(cid, name)[0]["qr_token"]

    first = await batch("first")
    printed = await batch("printed")
    (
        await client.patch(
            path, headers=ops, json={"grant_role_id": "beta", "auto_redeem_on_claim": False}
        )
    ).raise_for_status()
    role_url = roles + "/" + primary_role
    refs = await client.delete(role_url, headers=ops)
    if primary_role == "external_event_user":
        assert refs.status_code == 403
    else:
        assert refs.status_code == 409 and refs.json()["error"]["details"]["vouchers"] == 2
    second = await batch("second")

    async def claim(qr, phone, name):
        body = {"qr_token": qr, "phone": phone}
        (
            await client.post(
                "/api/auth/phone/send-code",
                json={**body, "purpose": "event_claim", "captcha_token": "mock-ok"},
            )
        ).raise_for_status()
        result = await client.post(
            "/api/public/events/claim", json={**body, "code": "314159", "display_name": name}
        )
        result.raise_for_status()
        return {
            "handoff_token": parse_qs(urlsplit(result.json()["web_login_url"]).query)[
                "handoff_token"
            ][0]
        }

    a = await claim(first, "13800001001", "Alice")
    (await client.patch(path, headers=ops, json={"auto_redeem_on_claim": True})).raise_for_status()
    b = await claim(second, "13800001002", "Bob")
    exchange = "/api/auth/phone/handoff"
    # A copied link carries no browser proof. The rightful browser still has both claims.
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=client._transport.app), base_url=client.base_url
    ) as other:
        preview = await other.get(exchange, params=a)
        assert preview.status_code == 200 and "access_token" not in preview.json()
        assert (await other.post(exchange, json=a)).json()["error"]["code"] == "HANDOFF_INVALID"
    switch = await client.post(exchange, headers=admin, json=a)
    assert (
        switch.status_code == 409
        and switch.json()["error"]["details"]["reason"] == "confirm_account_switch"
    )
    login = await client.post(exchange, headers=admin, json={**a, "confirm_switch": True})
    login.raise_for_status()
    assert (
        login.json()["user"]["role"] == primary_role and login.json()["voucher_status"] == "claimed"
    )
    alice = {"Authorization": "Bearer " + login.json()["access_token"]}
    assert (await client.post(exchange, json=a)).json()["error"]["code"] == "HANDOFF_INVALID"
    # Redisplaying the voucher alone does not credit the wallet.
    activated = await client.post(
        "/api/credits/redeem", headers=alice, json={"voucher_code": login.json()["voucher_code"]}
    )
    activated.raise_for_status()
    bob_session = await client.post(exchange, json=b)
    bob_session.raise_for_status()
    bob = {"Authorization": "Bearer " + bob_session.json()["access_token"]}
    assert bob_session.json()["user"]["role"] == "beta"
    assert bob_session.json()["voucher_status"] == "redeemed"
    later = None
    for permissions, expected in (([], 403), (["credentials"], 200), ([], 403)):
        (
            await client.patch(role_url, headers=ops, json={"permissions": permissions})
        ).raise_for_status()
        assert (await client.get("/api/auth/me", headers=alice)).json()[
            "permissions"
        ] == permissions
        assert (await client.get("/api/credentials", headers=alice)).status_code == expected
        assert (await client.get("/api/credentials", headers=bob)).status_code == 403
        if permissions:
            c = await claim(printed, "13800001003", "Carol")
            session = await client.post(exchange, json=c)
            session.raise_for_status()
            assert session.json()["user"]["role"] == primary_role
            later = {"Authorization": "Bearer " + session.json()["access_token"]}
        if later:
            assert (await client.get("/api/credentials", headers=later)).status_code == expected
    assert (await client.get("/api/filesystem/defaults", headers=alice)).status_code == 403
    assert (
        await client.patch(role_url, headers=admin, json={"permissions": ["users"]})
    ).status_code == 400
    rows = (await client.get(path + "/vouchers", headers=ops)).json()["items"]
    assert {(r["user_name"], r["user_phone"]) for r in rows} == {
        ("Alice", "13800001001"),
        ("Bob", "13800001002"),
        ("Carol", "13800001003"),
    }
    ledger = (await client.get(base + "/reconciliation", headers=admin)).json()["ledger"]
    assert ("Alice", "13800001001") in {(item["user_name"], item["user_phone"]) for item in ledger}
    return alice
