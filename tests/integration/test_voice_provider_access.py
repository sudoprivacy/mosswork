"""Voice routing, provider access and credential boundaries."""

import json
import os
import re

import pytest

from tests.support.auth import create_user


@pytest.mark.parametrize("permissions", [[], ["providers"], ["voice"]])
async def test_voice_credentials_require_voice_permission(env, permissions):
    client, server, admin = env
    sentinel = "sk-voice-access-regression-only"
    created = await client.post(
        "/api/admin/voice/providers",
        headers=admin,
        json={"name": "voice-test", "kind": "openai", "capability": "tts", "api_key": sentinel},
    )
    assert created.status_code == 201
    employee = await create_user(client, admin, username="employee", permissions=permissions)
    allowed = "voice" in permissions
    for path in ("/api/voice/providers", "/api/admin/voice/providers"):
        anonymous = await client.get(path)
        assert anonymous.status_code == 401
        assert sentinel not in anonymous.text
        response = await client.get(path, headers=employee)
        assert response.status_code == (200 if allowed else 403)
        assert (sentinel in response.text) is allowed
        assert (await client.get(path, headers=admin)).status_code == 200
    active = await client.get("/api/voice/active", headers=employee)
    assert active.status_code == 200
    assert sentinel not in active.text
    pid = created.json()["id"]
    patched = await client.patch(
        f"/api/admin/voice/providers/{pid}", headers=admin, json={"note": "new note"}
    )
    assert patched.status_code == 200
    assert server.services.voice_provider_repo.get(pid).api_key == sentinel


async def test_voice_routing_is_explicit_atomic_and_reversible(env, monkeypatch):
    from unittest.mock import AsyncMock

    from octop.infra.credits.guards import desktop_capabilities
    from octop.infra.voice import adapters

    client, server, admin = env
    path = "/api/voice/active"
    providers = "/api/admin/voice/providers"
    employee = await create_user(client, admin, username="listener", permissions=[])
    assert (await client.put(path, headers=employee, json={"enabled": False})).status_code == 403
    for name, capability in (("recognizer", "stt"), ("speaker", "tts")):
        response = await client.post(
            providers,
            headers=admin,
            json={
                "name": name,
                "kind": "openai",
                "capability": capability,
                "base_url": "https://example.test/v1",
                "api_key": "sample",
            },
        )
        assert response.status_code == 201
    initial = (await client.get(path, headers=admin)).json()
    assert initial["stt"] == initial["tts"] == "browser"
    assert initial["enabled"] is True
    routes = {"stt": "recognizer", "tts": "speaker", "enabled": True}
    saved = await client.put(path, headers=admin, json=routes)
    assert saved.json() == routes
    invalid = await client.put(path, headers=admin, json={"stt": "browser", "tts": "recognizer"})
    assert invalid.status_code == 400
    assert invalid.json()["error"]["code"] == "VOICE_CAPABILITY_MISMATCH"
    assert (await client.get(path, headers=admin)).json() == {**initial, **routes}

    calls = []

    async def speak(row, *args, **kwargs):
        calls.append(row.name)
        yield b"audio"

    stt = AsyncMock(return_value=adapters.STTResult(text="hello", confidence=1.0))
    monkeypatch.setattr(adapters, "transcribe_openai", stt)
    monkeypatch.setattr(adapters, "synthesize_openai", speak)
    audio = {"audio": ("input.wav", b"sound", "audio/wav")}
    assert (await client.post("/api/voice/stt", headers=admin, files=audio)).json()[
        "text"
    ] == "hello"
    assert stt.await_args.args[0].name == "recognizer"
    assert (
        await client.post("/api/voice/tts", headers=admin, json={"text": "test"})
    ).content == b"audio"
    assert calls == ["speaker"]
    db = server.services.db
    uid = server.services.user_repo.list()[0].id
    before = desktop_capabilities(db, uid)
    paused = await client.put(path, headers=admin, json={"enabled": False})
    assert paused.json() == {**routes, "enabled": False}
    assert desktop_capabilities(db, uid) == {
        **before,
        "speech_to_text": False,
        "text_to_speech": False,
    }
    assert (await client.post("/api/voice/stt", headers=admin, files=audio)).status_code == 400
    assert (
        await client.post(
            "/api/voice/tts", headers=admin, json={"text": "test", "provider": "edge"}
        )
    ).status_code == 400
    assert calls == ["speaker"]
    stt.assert_awaited_once()
    restored = await client.put(path, headers=admin, json={"enabled": True})
    assert restored.json() == routes
    assert desktop_capabilities(db, uid) == before
    assert (await client.put(path, headers=admin, json={"tts": "edge"})).json() == {
        **routes,
        "tts": "edge",
    }


@pytest.mark.slow
@pytest.mark.skipif(
    os.getenv("MOSSWORK_RUN_BROWSER_ACCEPTANCE") != "1",
    reason="Explicit built-dashboard browser acceptance",
)
async def test_voice_routes_in_browser(env):
    from playwright.async_api import async_playwright, expect

    from tests.support.http import serve_http

    client, _, admin = env
    async with serve_http(client._mosswork_app) as origin, async_playwright() as playwright:
        browser = await playwright.chromium.launch(
            channel=os.getenv("MOSSWORK_TEST_CHROMIUM_CHANNEL")
        )
        page = await browser.new_page(locale="zh-CN", viewport={"width": 1440, "height": 900})
        token = admin["Authorization"].removeprefix("Bearer ")
        await page.add_init_script("localStorage.setItem('auth_token', " + json.dumps(token) + ");")
        await page.goto(f"{origin}/admin/models?tab=voice")
        await page.get_by_role("button", name=re.compile("添加服务商|Add provider", re.I)).click(
            timeout=12000
        )
        drawer = page.get_by_role("dialog")
        await drawer.get_by_label(re.compile("服务商名称|Provider name")).fill("QA speech")
        await drawer.get_by_placeholder("API Key", exact=True).fill("mock-key")
        await drawer.get_by_label(re.compile("API 接入点|API Endpoint")).fill(
            "https://example.test/v1"
        )
        await drawer.get_by_label(re.compile("语音识别模型|Transcription model")).fill("qa-asr")
        await drawer.get_by_label(re.compile("语音合成模型|Speech synthesis model")).fill("qa-tts")
        await drawer.get_by_role("button", name=re.compile("^保\\s*存$|^Save$")).click()
        await expect(drawer).not_to_be_visible()
        before = (await client.get("/api/voice/active", headers=admin)).json()
        assert before["tts"] == before["stt"] == "browser"
        for model in ("qa-asr", "qa-tts"):
            await page.get_by_title(re.compile(r"^Browser Native ·")).first.click(timeout=5000)
            await page.get_by_text(f"QA speech · {model}", exact=True).click(timeout=5000)
        async with page.expect_response(
            lambda r: r.url.endswith("/api/voice/active") and r.request.method == "PUT"
        ) as saved:
            await page.get_by_role("button", name=re.compile("保存路由|Save routing")).click()
        assert (await saved.value).status == 200
        await page.reload()
        for width in [1440, 390]:
            await page.set_viewport_size({"width": width, "height": 900})
            for model in ("qa-asr", "qa-tts"):
                await expect(page.get_by_text(f"QA speech · {model}", exact=True)).to_be_visible()
            assert await page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        await browser.close()
