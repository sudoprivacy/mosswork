"""Loopback-only Go workstation for isolated, owner-bound integration tests."""

import asyncio
import json
import os
import secrets
from contextlib import asynccontextmanager
from pathlib import Path


def bind_owner(directory: Path, owner: int, agent: str) -> Path:
    """Map the Go harness's sole disposable principal to one native agent."""
    grants = directory / "owners.json"
    grants.write_text(json.dumps([{"tenant": 4, "user": 9, "owner": owner, "agents": [agent]}]))
    return grants


@asynccontextmanager
async def workstation(directory: Path, transport: str):
    """Run the compiled Go loopback harness and built Enterprise workstation."""
    from playwright.async_api import async_playwright

    token = secrets.token_urlsafe()
    process = await asyncio.create_subprocess_exec(
        os.environ["ENTERPRISE_TEST_SERVER"],
        "-test.run=^TestWorkstationLoopback$",
        env={**os.environ, "NEXUS_TEST_ROOT": str(directory), "NEXUS_TEST_ACCESS": token},
    )
    try:
        address = directory / "test-url"
        async with asyncio.timeout(15):
            while not address.exists():
                await asyncio.sleep(0.1)
        origin = address.read_text()
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(channel="chrome", headless=True)
            page = await browser.new_page()
            await page.add_init_script(
                f"""localStorage.setItem('mosswork-auth',JSON.stringify({{version:0,state:{{
                token:'{token}',userId:'9',tenantId:4,expiresAt:Date.now()+240000}}}}))"""
            )
            await page.goto(origin + "/workstation/agents")
            link = page.locator('a[href*="thread="]').first
            await link.wait_for(timeout=10000)
            assert ("本機 ACP" if transport == "local" else "Nexus") in await link.inner_text()
            await link.click()
            try:
                yield page
            finally:
                await browser.close()
    finally:
        (directory / "done").touch()
        assert await asyncio.wait_for(process.wait(), timeout=5) == 0
