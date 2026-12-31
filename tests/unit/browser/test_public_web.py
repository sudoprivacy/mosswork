"""Public reader tests use synthetic pages and never make external requests."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import socket
import struct
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from octop.infra.browser import isolated, public_http, public_tools
from octop.infra.browser.public_http import PageError, PublicPage, public_url
from octop.infra.browser.public_tools import build_isolated_web_tools

SITE = "https://public.example"
BOARD = SITE + "/public-dashboards/share-key"
QUERY = SITE + "/api/public/dashboards/share-key/panels/1/query"
BODY = json.dumps(
    {
        "intervalMs": 15000,
        "maxDataPoints": 1000,
        "timeRange": {"from": "1798646400000", "to": "1798696800000"},
    }
)


@pytest.mark.parametrize(
    "value",
    [
        "http://localhost",
        "http://169.254.169.254/latest",
        "https://host.docker.internal",
        "http://10.0.0.1",
        "http://[::1]",
        "http://[::ffff:127.0.0.1]",
        "file:///etc/passwd",
        "http://public.example:8000",
        "https://public.example.",
        "https://a:b@public.example/",
        "ws://public.example/",
    ],
)
def test_only_anonymous_public_sites(value: str) -> None:
    with pytest.raises(PageError, match="blocked"):
        public_url(value)


@pytest.mark.asyncio
async def test_mixed_private_dns_answers_are_blocked(monkeypatch: pytest.MonkeyPatch) -> None:
    resolver = AsyncMock(
        return_value=[
            (socket.AF_INET, 1, 6, "", ("8.8.8.8", 443)),
            (socket.AF_INET, 1, 6, "", ("10.1.2.3", 443)),
        ]
    )
    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolver)
    with pytest.raises(PageError, match="blocked"):
        await PublicPage(SITE).document()
    resolver.assert_awaited_once()


@pytest.fixture
def pages(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    pages: dict[str, Any] = {}

    async def transport(origin: str) -> httpx.MockTransport:
        def handle(request: httpx.Request) -> httpx.Response:
            assert origin.removeprefix("https://") == request.url.host
            assert "cookie" not in request.headers and "authorization" not in request.headers
            status, headers, content = pages[str(request.url)]
            return httpx.Response(
                status, headers=headers, stream=httpx.ByteStream(content.encode())
            )

        return httpx.MockTransport(handle)

    monkeypatch.setattr(public_http, "pinned_https_transport", transport)
    return pages


@pytest.mark.asyncio
async def test_public_redirect_checked_every_hop(pages: dict[str, Any]) -> None:
    pages[SITE] = (302, {"location": "/next", "set-cookie": "key=secret"}, "")
    pages[SITE + "/next"] = (302, {"location": "http://169.254.169.254/latest"}, "")
    with pytest.raises(PageError, match="blocked"):
        await PublicPage(SITE).document()
    with pytest.raises(PageError, match="blocked"):
        await PublicPage(SITE).resource({"url": SITE + "/next", "method": "GET"})


@pytest.mark.asyncio
async def test_resource_policy(pages: dict[str, Any]) -> None:
    from octop.infra.browser.public_dashboard import Dashboard

    pages[QUERY] = (
        200,
        {"set-cookie": "secret", "content-type": "application/json"},
        '{"results":{}}',
    )
    page = PublicPage(BOARD)
    with pytest.raises(PageError, match="blocked"):
        await page.resource({"url": QUERY, "method": "POST", "body": BODY})
    page.dashboard = Dashboard(panels={"1": "Budget"})
    for url, method, body in [
        (QUERY.replace("/1/", "/2/"), "POST", BODY),
        (SITE, "DELETE", ""),
        (SITE, "POST", BODY),
        (QUERY + "?id=1", "POST", BODY),
        (QUERY.replace("share-key", "other"), "POST", BODY),
        (QUERY.replace("public.example", "other.example"), "POST", BODY),
        (QUERY, "POST", '{"write":1}'),
        ("http://127.0.0.1", "GET", ""),
    ]:
        with pytest.raises(PageError, match="blocked"):
            await page.resource({"url": url, "method": method, "body": body})
    result = await page.resource({"url": QUERY, "method": "POST", "body": BODY})
    assert result["status"] == 200
    assert "set-cookie" not in result["headers"]
    page.remaining = 1
    with pytest.raises(PageError, match="limit"):
        await page.resource({"url": QUERY, "method": "GET"})


def test_dashboard_tables_preserve_categories_and_descending_log_rows() -> None:
    from zoneinfo import ZoneInfo

    from octop.infra.browser.public_dashboard import Dashboard

    dashboard = Dashboard(panels={"1": "Usage", "2": "Cost", "3": "Series"})
    window = json.loads(BODY)["timeRange"]

    def record(panel: str, fields: list[tuple[str, str]], columns: list[list[Any]]) -> None:
        frame = {
            "schema": {"fields": [{"name": name, "type": kind} for name, kind in fields]},
            "data": {"values": columns},
        }
        data = json.dumps({"results": {"A": {"frames": [frame]}}}).encode()
        dashboard.record(panel, data, window)

    names = [f"model-{i}" for i in range(15)]
    record("1", [("model_name", "string"), ("tokens", "number")], [names, list(range(15))])
    times = [1798696800000 - i * 1000 for i in range(100)]
    record(
        "2",
        [("time", "time"), ("model", "string"), ("used_CNY", "number")],
        [times, ["model-0"] * 100, [0.125] * 100],
    )
    record("3", [("time", "time"), ("value", "number")], [times, list(range(100))])
    assert dashboard.complete
    usage, logs, series = json.loads(dashboard.summary(ZoneInfo("Asia/Shanghai")))
    assert [s["labels"]["model_name"] for s in usage["samples"]] == names
    assert sum(s["value"] for s in usage["samples"]) == 105
    assert all(s["data_at"] is None for s in usage["samples"])
    assert len(logs["samples"]) == 100
    assert logs["samples"][0]["data_at"] == "2026-12-31T14:00:00+08:00"
    assert logs["samples"][-1]["data_at"] < logs["samples"][0]["data_at"]
    assert len(series["samples"]) == 1 and series["samples"][0]["value"] == 0
    assert dashboard.daily_window() is None
    record("1", [("tokens", "number")], [list(range(257))])
    assert not dashboard.complete


@pytest.mark.asyncio
async def test_hot_switches_and_no_leaked_query(
    pages: dict[str, Any], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    disabled: set[str] = set()
    fetch, browser = build_isolated_web_tools(lambda: disabled, MagicMock(), "Asia/Shanghai")
    monkeypatch.setattr(
        public_tools,
        "render_page",
        render := AsyncMock(return_value={"url": SITE, "text": "Rendered test result"}),
    )
    url = SITE + "/report?token=share-secret"
    args = {"url": url}
    caplog.set_level(logging.INFO)
    pages[url] = (200, {"content-type": "text/html"}, "<p>Static data</p>")
    assert "Static data" in await fetch.ainvoke(args)
    assert "share-secret" not in caplog.text
    render.assert_not_awaited()
    pages[url] = (200, {"content-type": "text/html"}, "<div id='app'></div><script>42</script>")
    assert "Rendered test result" in await fetch.ainvoke(args)
    disabled.add("browser_use")
    assert "停用浏览器" in await fetch.ainvoke(args)
    assert "停用浏览器" in await browser.ainvoke(args)
    disabled.add("web_fetch")
    assert "停用抓取" in await fetch.ainvoke(args)
    render.assert_awaited_once()
    disabled.remove("browser_use")
    assert "Rendered test result" in await browser.ainvoke(args)
    assert render.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "code,html",
    [(401, ""), (403, ""), (200, "<input type=password>"), (200, "Verify you are human")],
)
async def test_denied_never_falls_back(
    pages: dict[str, Any], monkeypatch: pytest.MonkeyPatch, code: int, html: str
) -> None:
    pages[SITE] = (code, {"content-type": "text/html"}, html)
    monkeypatch.setattr(public_tools, "render_page", render := AsyncMock())
    for tool in build_isolated_web_tools(set, MagicMock(), "Asia/Shanghai"):
        assert "授权" in await tool.ainvoke({"url": SITE})
    render.assert_not_awaited()


@pytest.mark.asyncio
async def test_media_in_current_thread(
    pages: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from moss_harness.backends.thread_directory import active_thread_directory

    png = b"\x89PNG\r\n\x1a\n..."
    monkeypatch.setattr(
        public_tools,
        "render_page",
        AsyncMock(
            return_value={"url": SITE, "text": "Chart", "png": base64.b64encode(png).decode()}
        ),
    )
    pages[SITE] = (200, {"content-type": "text/html"}, "<p>chart</p>")
    workspace = AsyncMock()
    _, browser = build_isolated_web_tools(set, workspace, "UTC")
    token = active_thread_directory.set("threads/thr_a")
    try:
        result = await browser.ainvoke({"url": SITE, "screenshot": True, "target": "Chart"})
    finally:
        active_thread_directory.reset(token)
    assert result["type"] == "image"
    assert result["path"].startswith("threads/thr_a/outbound/screenshots/")
    workspace.aupload_bytes.assert_awaited_once_with(result["path"], png)


@pytest.mark.asyncio
async def test_screenshot_alone_is_not_report_evidence(
    pages: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    pages[BOARD] = (200, {"content-type": "text/html"}, "<p>Budget</p>")
    png = base64.b64encode(b"\x89PNG\r\n\x1a\n...").decode()
    monkeypatch.setattr(
        public_tools,
        "render_page",
        AsyncMock(return_value={"url": BOARD, "text": "Budget", "png": png}),
    )
    _, browser = build_isolated_web_tools(set, AsyncMock(), "UTC")
    reads: dict[str, Any] = {}
    token = public_tools.scheduled_reads.set(reads)
    try:
        image = await browser.ainvoke({"url": BOARD, "screenshot": True})
        assert image["type"] == "image"
        assert reads == {BOARD: "incomplete"}
    finally:
        public_tools.scheduled_reads.reset(token)


@pytest.mark.asyncio
async def test_cancellation_closes_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    opened = asyncio.Event()
    worker = MagicMock()
    monkeypatch.setattr(isolated, "_Container", lambda: worker)

    async def wait_for_page(*args: Any) -> None:
        opened.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(isolated, "_exchange", wait_for_page)
    task = asyncio.create_task(
        isolated.render_page(PublicPage(SITE), timezone="UTC", screenshot=False, target="")
    )
    await asyncio.wait_for(opened.wait(), 3)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    worker.close.assert_called_once()


@pytest.mark.asyncio
async def test_missing_browser_does_not_disable_static_reads(
    monkeypatch: pytest.MonkeyPatch, pages: dict[str, Any]
) -> None:
    monkeypatch.delenv("MOSSWORK_SANDBOX_IMAGE", raising=False)
    fetch, browser = build_isolated_web_tools(set, MagicMock(), "UTC")
    pages[SITE] = (200, {"content-type": "text/html"}, "<p>Article</p>")
    assert "隔离浏览器不可用" in await browser.ainvoke({"url": SITE})
    assert "Article" in await fetch.ainvoke({"url": SITE})


@pytest.mark.asyncio
async def test_docker_frame_boundaries_and_cleanup(
    pages: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from docker.client import DockerClient

    monkeypatch.setenv("MOSSWORK_SANDBOX_IMAGE", "moss-server:test")
    client = MagicMock()
    monkeypatch.setattr(DockerClient, "from_env", lambda **kwargs: client)
    container = client.containers.create.return_value
    parent, child = socket.socketpair()
    container.attach_socket.return_value = parent
    pages[SITE] = (200, {"content-type": "text/html"}, "sample")
    reader = child.makefile("rb")

    def frame(data: bytes) -> bytes:
        return struct.pack(">BxxxI", 1, len(data)) + data

    def peer() -> None:
        child.settimeout(5)
        assert json.loads(reader.readline())["url"] == SITE
        message = json.dumps({"id": 0, "request": {"url": SITE, "method": "GET"}}).encode()
        child.sendall(frame(message[:9]) + frame(message[9:] + b"\n"))
        assert base64.b64decode(json.loads(reader.readline())["data"]) == b"sample"
        child.sendall(frame(b'{"result":{"text":"success"}}\n'))

    try:
        result, _ = await asyncio.gather(
            isolated.render_page(PublicPage(SITE), timezone="UTC", screenshot=False, target=""),
            asyncio.to_thread(peer),
        )
        assert result == {"text": "success"}
        options = client.containers.create.call_args.kwargs
        assert options["network_mode"] == "none"
        assert options["read_only"] and "volumes" not in options
        assert options["cap_drop"] == ["ALL"]
        assert options["environment"] == {"HOME": "/tmp"}
        assert not options["use_config_proxy"]
        container.remove.assert_called_once_with(force=True)
        client.close.assert_called_once()
    finally:
        reader.close()
        child.close()
        parent.close()
