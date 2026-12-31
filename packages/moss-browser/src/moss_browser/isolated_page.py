"""Single page reader for an offline, disposable container.

The broker supplies every response. No profile, CDP listener, or host filesystem
is shared with the agent. Never launch this worker as a host fallback.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import itertools
import json
import sys
from collections.abc import Awaitable, Callable
from typing import Any

from playwright.async_api import Browser, Error, Route, async_playwright

Resource = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]


async def read_page(
    browser: Browser, job: dict[str, Any], resource: Resource
) -> dict[str, Any]:
    context = await browser.new_context(
        accept_downloads=False,
        service_workers="block",
        # Minimal Linux images can expose en-US@posix, which Intl rejects.
        locale="zh-CN" if job.get("locale") == "zh" else "en-US",
        timezone_id=job["timezone"],
        viewport={"width": 1440, "height": 1000},
    )
    pending = 0
    denied = ""
    try:
        page = await context.new_page()
        context.on("page", lambda popup: asyncio.create_task(popup.close()))
        if hasattr(context, "route_web_socket"):
            await context.route_web_socket("**/*", lambda ws: ws.close())

        async def route_request(route: Route) -> None:
            nonlocal pending, denied
            request = route.request
            primary = (
                request.is_navigation_request() and request.frame == page.main_frame
            )
            essential = primary or request.resource_type in {"xhr", "fetch"}
            pending += 1
            try:
                if request.method not in {"GET", "POST"}:
                    await route.abort()
                    return
                result = await resource(
                    {
                        "url": request.url,
                        "method": request.method,
                        "body": (request.post_data or "")[:16385]
                        if request.method == "POST"
                        else "",
                    }
                )
                if error := result.get("error"):
                    if primary or (essential and request.method == "GET"):
                        denied = error
                    await route.abort()
                    return
                if essential and result["status"] in {401, 403}:
                    denied = "authorization"
                await route.fulfill(
                    status=result["status"],
                    headers=result["headers"],
                    body=base64.b64decode(result["data"]),
                )
            except Error:
                # The page can close while a subresource is in flight.
                with contextlib.suppress(Error):
                    await route.abort()
            finally:
                pending -= 1

        await context.route("**/*", route_request)
        try:
            response = await page.goto(
                job["url"], wait_until="domcontentloaded", timeout=30000
            )
        except Error:
            return {"error": denied or "unavailable"}
        if not response or not response.ok:
            return {"error": denied or "unavailable"}

        # Wait for real DOM changes and pending requests, including lazy panels.
        target = job.get("target", "").strip()
        last = ""
        stable = 0
        for step in range(60):
            if denied:
                return {"error": denied}
            if await page.locator("input[type=password]:visible").count():
                return {"error": "authorization"}
            text = await page.evaluate("() => document.body.innerText.slice(0, 32000)")
            stable = stable + 1 if text == last and not pending else 0
            last = text
            if target and target.casefold() not in text.casefold():
                stable = 0
            if step < 10 and await page.evaluate(
                """() => {
                  if (window.scrollY + innerHeight >= document.body.scrollHeight)
                    return false;
                  window.scrollBy(0, innerHeight * .85);
                  return true;
                }"""
            ):
                stable = 0
            if (
                stable >= 4
                and text.strip()
                and not await page.locator(
                    '[aria-busy="true"]:visible, [role=progressbar]:visible'
                ).count()
            ):
                break
            await asyncio.sleep(0.25)
        if denied:
            return {"error": denied}
        if target and target.casefold() not in last.casefold():
            return {"error": "incomplete"}
        result = {"text": last, "url": page.url}
        if job["screenshot"]:
            await page.evaluate("() => window.scrollTo(0, 0)")
            if target:
                region = page.get_by_text(target, exact=False).first
                # Prefer the enclosing chart/card over an isolated title.
                panel = region.locator(
                    "xpath=ancestor::*[self::section or self::article or "
                    "@data-panelid or @role='region'][1]"
                )
                if await panel.count():
                    region = panel
                png = await region.screenshot(timeout=5000, animations="disabled")
            else:
                png = await page.screenshot(timeout=5000, animations="disabled")
            if len(png) > 4 * 1024 * 1024:
                return {"error": "limit"}
            result["png"] = base64.b64encode(png).decode("ascii")
        return result
    finally:
        await context.close()


async def _main() -> dict[str, Any]:
    reader = asyncio.StreamReader(limit=12 * 1024 * 1024)
    loop = asyncio.get_running_loop()
    await loop.connect_read_pipe(
        lambda: asyncio.StreamReaderProtocol(reader), sys.stdin
    )
    job = json.loads(await reader.readline())
    waiting: dict[int, asyncio.Future[dict[str, Any]]] = {}
    ids = itertools.count()
    slots = asyncio.Semaphore(8)

    async def resource(request: dict[str, Any]) -> dict[str, Any]:
        async with slots:
            key = next(ids)
            waiting[key] = loop.create_future()
            try:
                print(json.dumps({"id": key, "request": request}), flush=True)
                return await waiting[key]
            finally:
                waiting.pop(key, None)

    async def receive() -> None:
        try:
            while data := await reader.readline():
                message = json.loads(data)
                future = waiting.get(message["id"])
                if future and not future.done():
                    future.set_result(message)
        finally:
            for future in waiting.values():
                if not future.done():
                    future.set_result({"error": "unavailable"})

    receiver = asyncio.create_task(receive())
    try:
        async with async_playwright() as driver:
            browser = await driver.chromium.launch(headless=True)
            try:
                return await read_page(browser, job, resource)
            finally:
                await browser.close()
    finally:
        receiver.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await receiver


if __name__ == "__main__":
    try:
        output = asyncio.run(asyncio.wait_for(_main(), 50))
    except Exception:
        output = {"error": "browser_unavailable"}
    print(json.dumps({"result": output}), flush=True)
