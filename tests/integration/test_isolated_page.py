"""Real Chromium over intercepted, offline fixture sites."""

from __future__ import annotations

import base64
import json
import os
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
from moss_browser.isolated_page import read_page
from playwright.async_api import Error, async_playwright

from octop.infra.browser import public_http
from octop.infra.browser.isolated import render_page
from octop.infra.browser.public_http import PublicPage


@pytest.mark.skipif(
    not os.environ.get("MOSSWORK_SANDBOX_IMAGE"),
    reason="Requires a local enterprise image and Docker socket",
)
@pytest.mark.asyncio
async def test_offline_container_broker_and_dashboard(monkeypatch: pytest.MonkeyPatch) -> None:
    requests: list[str] = []
    html = """<body><div id="app">loading</div><script>
        async function showPanel() {
          new Intl.NumberFormat(navigator.language).format(123);
          if (navigator.language !== "zh-CN") throw Error("unexpected browser language");
          await fetch('/api/public/dashboards/shared');
          let data = await fetch('/api/public/dashboards/shared/panels/1/query', {
            method: 'POST', body: JSON.stringify({
              intervalMs: 15000, maxDataPoints: 800,
              queryCachingTTL: 0,
              timeRange: {from:"1798646400000",to:"1798696800000",timezone:"Asia/Shanghai"}
            })
          });
          const result = await data.json();
          document.querySelector("#app").innerText =
            "Budget " + result.results.A.frames[0].data.values[1][0];
        }
        showPanel();
    </script></body>"""

    async def transport(origin: str) -> httpx.MockTransport:
        assert origin == "https://charts.example"

        def handle(request: httpx.Request) -> httpx.Response:
            requests.append(request.url.path)
            mime = "application/json"
            if request.url.path == "/public-dashboards/shared":
                mime = "text/html"
                text = html
            elif request.url.path == "/api/public/dashboards/shared":
                text = json.dumps(
                    {
                        "dashboard": {
                            "timepicker": {"hidden": False},
                            "panels": [{"id": 1, "title": "Budget", "targets": [{"refId": "A"}]}],
                        }
                    }
                )
            elif request.url.path == "/api/public/dashboards/shared/panels/1/query":
                assert request.method == "POST"
                end_ms = int(json.loads(request.content)["timeRange"]["to"])
                text = json.dumps(
                    {
                        "results": {
                            "A": {
                                "frames": [
                                    {
                                        "schema": {
                                            "fields": [
                                                {"type": "time"},
                                                {"type": "number", "name": "USD"},
                                            ]
                                        },
                                        "data": {"values": [[end_ms], [100.75]]},
                                    }
                                ]
                            }
                        }
                    }
                )
            else:
                return httpx.Response(404, stream=httpx.ByteStream(b""))
            return httpx.Response(
                200, headers={"content-type": mime}, stream=httpx.ByteStream(text.encode())
            )

        return httpx.MockTransport(handle)

    monkeypatch.setattr(public_http, "pinned_https_transport", transport)
    page = PublicPage("https://charts.example/public-dashboards/shared")
    await page.document()
    rendered = await render_page(
        page, timezone="Asia/Shanghai", screenshot=True, target="Budget", locale="zh"
    )
    assert rendered["text"] == "Budget 100.75"
    assert base64.b64decode(rendered["png"]).startswith(b"\x89PNG")
    assert page.dashboard and page.dashboard.complete
    assert page.dashboard.time_selection
    assert page.dashboard.panels["1"] == "Budget"
    assert page.dashboard.samples["1"][0]["value"] == 100.75
    assert requests.count("/public-dashboards/shared") == 1
    today, yesterday = await page.day_to_date(ZoneInfo("Asia/Shanghai"), 2)
    assert today.daily_window() is not None and yesterday.daily_window() is not None
    today_end = datetime.fromtimestamp(
        today.samples["1"][0]["timestamp_ms"] / 1000, ZoneInfo("Asia/Shanghai")
    )
    yesterday_end = datetime.fromtimestamp(
        yesterday.samples["1"][0]["timestamp_ms"] / 1000, ZoneInfo("Asia/Shanghai")
    )
    assert today_end - timedelta(days=1) == yesterday_end
    assert requests.count("/api/public/dashboards/shared/panels/1/query") == 3


@pytest.mark.asyncio
async def test_independent_dynamic_sites_and_fresh_contexts() -> None:
    requests: list[str] = []

    async def resource(request: dict[str, Any]) -> dict[str, Any]:
        url = request["url"]
        requests.append(url)
        if url.endswith("/data"):
            body = json.dumps({"balance": 123.45})
            mime = "application/json"
        elif url.endswith("/chart"):
            body = """<section><h1>Balance</h1><span>Loading</span></section>
            <script>
            const previous = document.cookie || "clean";
            document.cookie = "session=secret";
            fetch("/data").then(r => r.json()).then(data => {
              document.querySelector("span").innerText = previous + " " + data.balance;
            });
            </script>"""
            mime = "text/html"
        elif url.endswith("/news"):
            body = """<main>Loading</main><script>
            setTimeout(() => document.querySelector("main").innerText = "News ready", 200)
            </script>"""
            mime = "text/html"
        else:
            return {"error": "blocked"}
        return {
            "status": 200,
            "headers": {"content-type": mime},
            "data": base64.b64encode(body.encode()).decode(),
        }

    async with async_playwright() as driver:
        try:
            browser = await driver.chromium.launch(
                channel=None if Path(driver.chromium.executable_path).exists() else "chrome"
            )
        except Error as exc:
            if "doesn't exist" in str(exc) or "not found" in str(exc):
                pytest.skip("No local Chromium installed")
            raise
        try:
            job = {
                "url": "https://a.example/chart",
                "timezone": "Asia/Shanghai",
                "screenshot": True,
                "target": "Balance",
            }
            for _ in range(2):
                chart = await read_page(browser, job, resource)
                assert "clean 123.45" in chart["text"]
                assert base64.b64decode(chart["png"]).startswith(b"\x89PNG")
                assert not browser.contexts
            result = await read_page(
                browser,
                {
                    "url": "https://b.example/news",
                    "timezone": "UTC",
                    "screenshot": False,
                    "target": "News",
                },
                resource,
            )
            assert result["text"] == "News ready"
            assert requests.count("https://a.example/data") == 2
        finally:
            await browser.close()
