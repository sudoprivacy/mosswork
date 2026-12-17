"""Optional merchant configuration must not block the server or wallet."""

from __future__ import annotations

import asyncio
import json
import os
import re
import threading
from pathlib import Path

import pytest

from octop.config import PaymentSettings, PaymentSource, PaymentUnavailable
from tests.support.app import mosswork_client, write_mosswork_config
from tests.support.auth import auth_header, bootstrap_admin, create_user


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_field", ["public_base", "private_key"])
async def test_server_and_wallet_start_while_payment_config_is_unavailable(
    tmp_mosswork_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    bad_field: str,
) -> None:
    merchant = {
        "merchant_code": "test-merchant",
        "public_base": "http://wallet.invalid",
        "private_key": "invalid-private-key",
        "fuiou_public_key": "invalid-public-key",
    }
    if bad_field == "public_base":
        merchant["public_base"] = "http://wallet.invalid?test=private-parameter"
    write_mosswork_config(tmp_mosswork_home, fuiou=merchant)
    release = threading.Event()
    started = threading.Event()
    load = PaymentSource.load

    def slow_load(source: PaymentSource) -> PaymentSettings:
        started.set()
        assert release.wait(30)
        return load(source)

    monkeypatch.setattr(PaymentSource, "load", slow_load)
    try:
        async with mosswork_client(tmp_mosswork_home) as (client, server):
            assert await asyncio.to_thread(started.wait, 3)
            assert server.services is not None
            config = server.services.config
            assert config.fuiou is PaymentUnavailable.LOADING
            assert (await client.get("/api/health")).status_code == 200
            await bootstrap_admin(client, tmp_mosswork_home)
            admin = await auth_header(client)
            payer = await create_user(client, admin, username="payer", role="external_event_user")
            payer["Accept-Language"] = "zh"
            assert (await client.get("/api/credits/summary", headers=payer)).status_code == 200
            for method in ("fuiou_wechat", "fuiou_alipay"):
                if method == "fuiou_alipay":
                    release.set()
                    async with asyncio.timeout(5):
                        while config.fuiou is PaymentUnavailable.LOADING:
                            await asyncio.sleep(0.01)
                    assert config.fuiou is PaymentUnavailable.INVALID
                options = await client.get("/api/credits/recharge-options", headers=payer)
                assert options.json()["configured"] is False
                result = await client.post(
                    "/api/credits/recharge-orders",
                    headers=payer,
                    json={"provider": method, "amount_cny": "10", "idempotency_key": method},
                )
                assert result.status_code == 503
                assert result.json()["error"] == {
                    "code": "PAYMENT_FAILED",
                    "message": "支付失败",
                    "details": {},
                }
            assert (await client.get("/api/credits/recharge-orders", headers=payer)).json() == {
                "items": []
            }
            assert (await client.get("/api/health")).status_code == 200
            assert bad_field in caplog.text
            assert "private-parameter" not in caplog.text
            assert "invalid-private-key" not in caplog.text
    finally:
        release.set()


@pytest.mark.slow
@pytest.mark.skipif(
    os.getenv("MOSSWORK_RUN_BROWSER_ACCEPTANCE") != "1",
    reason="Explicit built-dashboard browser acceptance",
)
@pytest.mark.asyncio
async def test_wallet_hides_payment_config_errors_in_browser(tmp_mosswork_home: Path) -> None:
    from playwright.async_api import async_playwright, expect

    from tests.support.http import serve_http

    write_mosswork_config(tmp_mosswork_home, fuiou={"public_base": "invalid"})
    async with mosswork_client(tmp_mosswork_home) as (client, _server):
        await bootstrap_admin(client, tmp_mosswork_home)
        admin = await auth_header(client)
        payer = await create_user(client, admin, username="payer", role="external_event_user")
        async with serve_http(client._mosswork_app) as origin, async_playwright() as playwright:
            browser = await playwright.chromium.launch(
                channel=os.getenv("MOSSWORK_TEST_CHROMIUM_CHANNEL")
            )
            page = await browser.new_page(locale="zh-CN")
            token = payer["Authorization"].removeprefix("Bearer ")
            await page.add_init_script(
                "localStorage.setItem('auth_token', " + json.dumps(token) + ");"
            )
            await page.goto(f"{origin}/wallet")
            pay = page.get_by_role("button", name="立即充值")
            error = page.get_by_text("支付失败", exact=True)
            await expect(pay).to_be_enabled()
            await expect(error).to_have_count(0)
            for channel in ("微信支付", "支付宝"):
                await page.get_by_text(channel, exact=True).first.click()
                async with page.expect_response("**/api/credits/recharge-orders") as result:
                    await pay.click()
                assert (await result.value).status == 503
                await expect(error.first).to_be_visible()
                await expect(page.locator("body")).not_to_contain_text(
                    re.compile("富友|fuiou|public_base", re.I)
                )
                await expect(page).to_have_url(f"{origin}/wallet")
            await page.reload()
            await expect(pay).to_be_enabled()
            await browser.close()
        assert (await client.get("/api/credits/recharge-orders", headers=payer)).json() == {
            "items": []
        }
