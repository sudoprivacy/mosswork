"""HTTP 403 boundaries for external event accounts."""

from __future__ import annotations

import json
import os
import re

import httpx
import pytest

from octop.infra.server import MossworkServer
from octop.infra.users.permissions import BASELINE_PERMISSIONS
from tests.support.app import mosswork_client
from tests.support.auth import (
    TEST_PASSWORD,
    auth_header,
    bootstrap_admin,
    create_user,
    seed_openai_provider,
)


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
        "/api/desktop/status",
        "/api/admin/promos/campaigns",
        "/api/providers",
        "/api/admin/recharge-orders",
        "/api/admin/cards",
        "/api/admin/promos/reconciliation",
        "/api/admin/promos/reconciliation/campaigns",
        "/api/admin/finance/reconciliation",
    ):
        response = await client.get(path, headers=guest)
        assert response.status_code == 403, path
    assert (await client.get("/api/browser/env-status", headers=guest)).status_code == 200
    chat = await client.get("/api/agents", headers=guest)
    assert chat.status_code != 403
    assert (await client.post("/api/admin/refunds/1/approve", headers=guest)).status_code == 403


@pytest.mark.asyncio
async def test_reconciliation_requires_staff_finance_permission(env):
    client, server, admin = env
    await create_user(
        client,
        admin,
        username="finance-reader",
        password=TEST_PASSWORD,
        role="user",
        permissions=["billing.finance"],
    )
    staff = await auth_header(client, username="finance-reader", password=TEST_PASSWORD)
    paths = (
        "/api/admin/finance/reconciliation",
        "/api/admin/promos/reconciliation",
        "/api/admin/promos/reconciliation/campaigns",
        "/api/admin/promos/reconciliation/export.xlsx",
    )
    for path in paths:
        assert (await client.get(path, headers=staff)).status_code == 200, path
    assert (await client.get("/api/admin/promos/campaigns", headers=staff)).status_code == 403
    role = "/api/users/roles/external_event_user"
    (
        await client.patch(role, headers=admin, json={"permissions": ["billing.finance"]})
    ).raise_for_status()
    with server.services.db.transaction() as conn:
        conn.execute("UPDATE users SET role='external_event_user' WHERE username='finance-reader'")
    event = await auth_header(client, username="finance-reader", password=TEST_PASSWORD)
    for path in paths:
        assert (await client.get(path, headers=event)).status_code == 403, path


@pytest.mark.asyncio
@pytest.mark.parametrize("primary_role", ["alpha", "external_event_user"])
async def test_operator_role_snapshots_and_browser_bound_claim_login(
    tmp_mosswork_home, monkeypatch, primary_role
):
    async with mosswork_client(tmp_mosswork_home) as (client, server):
        await bootstrap_admin(client, tmp_mosswork_home)
        admin = await auth_header(client)
        await seed_openai_provider(client, admin)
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
        permissions=["promo_campaigns", "promo_roles", *sorted(BASELINE_PERMISSIONS)],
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
    assert {r["value"] for r in choices} == {"external_event_user", "user", "alpha", "beta"}
    created = await client.post(
        base + "/campaigns",
        headers=ops,
        json={
            "slug": "event",
            "name": "Event",
            "amount_cny": "1.23",
            "valid_days": 7,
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
    (
        await client.patch(role_url, headers=admin, json={"permissions": ["users"]})
    ).raise_for_status()
    assert (await client.get("/api/users/page", headers=alice)).status_code == 200
    (await client.patch(role_url, headers=admin, json={"permissions": []})).raise_for_status()
    assert (await client.get("/api/users/page", headers=alice)).status_code == 403
    rows = (await client.get(path + "/vouchers", headers=ops)).json()["items"]
    assert {(r["user_name"], r["user_phone"]) for r in rows} == {
        ("Alice", "13800001001"),
        ("Bob", "13800001002"),
        ("Carol", "13800001003"),
    }
    ledger = (await client.get(base + "/reconciliation", headers=admin)).json()["ledger"]
    assert ("Alice", "13800001001") in {(item["user_name"], item["user_phone"]) for item in ledger}
    wallet = (await client.get("/api/credits/summary", headers=alice)).json()
    assert wallet["billing_enabled"] and wallet["available_micro_cny"] == 1_230_000
    assert len(wallet["active_grants"]) == 1
    grant = wallet["active_grants"][0]
    with server.services.db.connect() as conn:
        issued = conn.execute(
            "SELECT created_at FROM credit_grants WHERE id=?", (grant["id"],)
        ).fetchone()
    assert grant["expires_at"] == issued["created_at"] + 7 * 86400
    agent_list = (await client.get("/api/agents", headers=alice)).json()
    agent_path = "/api/agents/" + agent_list[0]["agent_id"]

    for resource in ("tool-settings", "subagents"):
        (await client.get(f"{agent_path}/{resource}", headers=alice)).raise_for_status()
        assert (await client.get(f"{agent_path}/{resource}", headers=bob)).status_code == 403

    for name, data, media in (
        ("note.txt", b"hello", "text/plain"),
        ("note.png", b"\x89PNG\r\n\x1a\n", "image/png"),
    ):
        response = await client.post(
            agent_path + "/upload", headers=alice, files={"file": (name, data, media)}
        )
        response.raise_for_status()
        read = await client.get(response.json()["access_url"], headers=alice)
        assert read.status_code == 200 and read.content == data
        assert (await client.get(response.json()["access_url"], headers=bob)).status_code == 403
    assert (
        await client.get(
            agent_path + "/workspace/download", params={"path": "SOUL.md"}, headers=alice
        )
    ).status_code == 200

    for permissions, expected in (
        ([], 403),
        (["skill_packages", "connectors", "knowledge_bases"], 200),
        ([], 403),
    ):
        (
            await client.patch(role_url, headers=admin, json={"permissions": permissions})
        ).raise_for_status()
        for endpoint in (
            agent_path + "/skill-packages",
            agent_path + "/skills",
            "/api/skill-packages",
            "/api/connector-instances",
            "/api/knowledge-bases/capability",
        ):
            result = await client.get(endpoint, headers=alice)
            assert result.status_code == (expected if endpoint == "/api/skill-packages" else 200), (
                endpoint,
                result.text,
            )
        assert (await client.get("/api/credits/summary", headers=alice)).json() == wallet
    uid = (await client.get("/api/auth/me", headers=alice)).json()["id"]
    (
        await client.patch(roles + "/beta", headers=admin, json={"permissions": ["skill_packages"]})
    ).raise_for_status()
    (
        await client.patch(f"/api/users/{uid}", headers=admin, json={"role": "beta"})
    ).raise_for_status()
    (
        await client.patch(
            roles + "/beta",
            headers=admin,
            json={"permissions": ["skill_packages", "monitoring_view"]},
        )
    ).raise_for_status()
    (
        await client.patch(f"/api/users/{uid}", headers=admin, json={"role": "beta"})
    ).raise_for_status()
    switched = (await client.get("/api/auth/me", headers=alice)).json()
    assert "monitoring_view" in switched["permissions"]
    assert switched["promo_registered"] and switched["role"] == "beta"
    assert (await client.get(agent_path + "/skill-packages", headers=alice)).status_code == 200
    assert (await client.get("/api/connector-instances", headers=alice)).status_code == 200
    assert (await client.get("/api/credits/summary", headers=alice)).json() == wallet
    (
        await client.patch(f"/api/users/{uid}", headers=admin, json={"role": primary_role})
    ).raise_for_status()
    (await client.patch(agent_path, headers=admin, json={"is_shared": True})).raise_for_status()
    uploaded = await client.post(
        agent_path + "/upload", headers=alice, files={"file": ("brief.txt", b"mine", "text/plain")}
    )
    uploaded.raise_for_status()
    scoped = uploaded.json()
    assert scoped["workspace_path"].startswith(f"inbound/{uid}/")
    assert (await client.get(scoped["access_url"], headers=alice)).content == b"mine"
    assert (await client.get(scoped["access_url"], headers=bob)).status_code == 403
    return alice


@pytest.mark.slow
@pytest.mark.skipif(
    os.getenv("MOSSWORK_RUN_BROWSER_ACCEPTANCE") != "1",
    reason="Explicit built-dashboard browser acceptance",
)
async def test_event_chat_and_personalization_in_browser(tmp_mosswork_home, monkeypatch):
    from playwright.async_api import async_playwright, expect

    from tests.support.http import serve_http

    async with mosswork_client(tmp_mosswork_home) as (client, server):
        await bootstrap_admin(client, tmp_mosswork_home)
        admin = await auth_header(client)
        await seed_openai_provider(client, admin)
        role = "external_event_user"
        alice = await _exercise_campaign_flow(client, server, admin, monkeypatch, role)
        role_url = "/api/users/roles/" + role
        grants = ["skill_packages", "connectors", "knowledge_bases"]
        (
            await client.patch(role_url, headers=admin, json={"permissions": grants})
        ).raise_for_status()
        aid = (await client.get("/api/agents", headers=alice)).json()[0]["agent_id"]
        async with serve_http(client._mosswork_app) as origin, async_playwright() as playwright:
            browser = await playwright.chromium.launch(
                channel=os.getenv("MOSSWORK_TEST_CHROMIUM_CHANNEL")
            )
            page = await browser.new_page()
            token = alice["Authorization"].removeprefix("Bearer ")
            await page.add_init_script(
                "localStorage.setItem('auth_token', " + json.dumps(token) + ");"
            )
            await page.goto(f"{origin}/chat/{aid}")
            await expect(
                page.get_by_role("button", name=re.compile("上传附件|Upload attachment", re.I))
            ).to_be_visible()
            await page.get_by_test_id("composer-plus").click()
            panel = page.get_by_role("tooltip").filter(
                has=page.get_by_role("button", name=re.compile("连接器|Connectors", re.I))
            )
            capability = (await client.get("/api/knowledge-bases/capability", headers=alice)).json()
            knowledge = panel.get_by_text(re.compile("知识库|Knowledge bases", re.I))
            if capability["usable"]:
                await expect(knowledge).to_be_visible()
            else:
                await expect(knowledge).to_have_count(0)
            for label in ("连接器|Connectors", "技能|Skills"):
                await expect(panel.get_by_text(re.compile(label, re.I)).first).to_be_visible()
            await page.goto(f"{origin}/personalization/skills")
            packages = page.get_by_role("tab", name=re.compile("^(技能包|Skill packages)$", re.I))
            await expect(packages).to_be_visible(timeout=10000)
            async with page.expect_response(
                lambda r: r.url.split("?")[0].endswith(f"/agents/{aid}/skill-packages")
            ) as response:
                await packages.click(timeout=10000)
            assert (await response.value).status == 200
            for tab, resource in (("tools", "tool-settings"), ("subagents", "subagents")):
                async with page.expect_response(
                    lambda r, endpoint=f"/agents/{aid}/{resource}": r.url.split("?")[0].endswith(
                        endpoint
                    )
                ) as load:
                    await page.goto(f"{origin}/personalization/{tab}")
                assert (await load.value).status == 200
            await browser.close()
