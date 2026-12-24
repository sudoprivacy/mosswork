"""Begin in a dashboard and resume the original native thread over the private socket."""

import asyncio
import json
import os
import tempfile
from contextlib import asynccontextmanager, nullcontext
from pathlib import Path

import httpx
import pytest

from octop.infra.agents.acp_chat import register_acp_agent
from tests.support.app import mosswork_client, write_mosswork_config
from tests.support.auth import auth_header, bootstrap_admin
from tests.support.http import chat_ws_path, serve_http, ws_chat_turn, ws_connect
from tests.support.managed_acp import managed_runtime, provider
from tests.support.sudocode_loopback import deep_profile, model_app, write_profile


@pytest.mark.parametrize(
    ("engine", "runtime"),
    [
        ("sudocode", "local"),
        ("deepagent", "local"),
        ("sudocode", "managed"),
        ("sudocode", "cohost"),
        ("deepagent", "managed"),
    ],
)
async def test_resume_across_products(tmp_mosswork_home, tmp_path, monkeypatch, engine, runtime):
    local = runtime == "local"
    if not local and not os.environ.get("MOSSWORK_TEST_NEXUS_DAEMON"):
        pytest.skip("Requires Nexus daemon")
    if runtime == "cohost" and not os.environ.get("MOSSWORK_TEST_COHOST_PATH"):
        pytest.skip("Requires cohost")
    if (
        engine == "sudocode"
        and runtime != "cohost"
        and not os.environ.get("MOSSWORK_TEST_SCODE_PATH")
    ):
        pytest.skip("Requires SudoCode")
    if engine == "sudocode" and local:
        monkeypatch.setattr(
            "octop.infra.native_host.stdio.which", lambda _: os.environ["MOSSWORK_TEST_SCODE_PATH"]
        )
    requests = []
    home = tmp_mosswork_home
    write_mosswork_config(home)
    transport_name = "stdio" if local else "nexus"
    memory_mode = "skip"
    if engine == "sudocode" and os.getenv("MOSSWORK_NATIVE_MEMORY") == "1":
        memory_mode = (
            os.getenv("MOSSWORK_TEST_COHOST_MEMORY", "read") if runtime == "cohost" else "read"
        )
        assert memory_mode in ("read", "unsupported")
    reply = "Local stream reply " if local else "isolated-result-"
    async with serve_http(model_app(requests) if local else provider(requests)) as url:
        if local:
            profile = home / "profile"
            (write_profile if engine == "sudocode" else deep_profile)(profile, url)
            node = nullcontext(None)
        else:
            node = managed_runtime(
                tmp_path / "runtime",
                engine=engine,
                cohost=runtime == "cohost",
                url=url,
                memory=b"operator-memory-fixture" if memory_mode != "skip" else None,
            )
        with node as live:
            if live is not None:
                profile = live.profile
            async with mosswork_client(home, patch_llm=False) as (client, server):
                await bootstrap_admin(client, home)
                owner = server.services.user_repo.get_by_username("admin").id
                agent = register_acp_agent(
                    server.services.repos,
                    owner,
                    "Ops",
                    profile,
                    engine=engine,
                    transport=transport_name,
                )
            async with mosswork_client(home, patch_llm=False) as (client, server):
                auth = await auth_header(client)
                thread = (await client.post(f"/api/agents/{agent}/threads", headers=auth)).json()[
                    "thread_id"
                ]
                async with ws_connect(client._mosswork_app, chat_ws_path(agent, auth)) as ws:
                    await ws.send_json(
                        {"type": "user_turn", "thread_id": thread, "text": "question-1"}
                    )
                    frames = await ws.drain_turn(timeout=65)
                assert reply + "1" in "".join(f["content"] for f in frames if f["type"] == "token")
                original = server.services.repos.acp_repo.resolve(agent, thread, owner).session_id
                assert original
                if memory_mode == "read" and local:
                    memory = (
                        server.services.paths.root
                        / "native"
                        / agent
                        / "workspace"
                        / ".nexus/sudocode/memory"
                    )
                    memory.mkdir(parents=True, exist_ok=True)
                    (memory / "login.md").write_text("operator-memory-fixture")
            with tempfile.TemporaryDirectory(dir="/tmp") as private:
                grants = Path(private) / "owners.json"
                grants.write_text(
                    json.dumps([{"tenant": 4, "user": 9, "owner": owner, "agents": [agent]}])
                )
                monkeypatch.setenv("MOSSWORK_ACP_DIRECTORY", private)
                socket = str(Path(private) / "controller.sock")
                async with mosswork_client(home, patch_llm=False) as (client, server):
                    public = await client.get(
                        "/sessions", headers={"x-enterprise-tenant": "4", "x-enterprise-user": "9"}
                    )
                    assert "application/json" not in public.headers.get("content-type", "")
                    assert thread not in public.text and original not in public.text
                    transport = httpx.AsyncHTTPTransport(uds=socket)
                    async with httpx.AsyncClient(
                        base_url="http://controller", transport=transport, timeout=65
                    ) as enterprise:
                        assert (await enterprise.get("/sessions")).status_code == 403
                        enterprise.headers.update(
                            {"x-enterprise-tenant": "4", "x-enterprise-user": "9"}
                        )
                        catalog = await enterprise.get("/sessions")
                        assert catalog.status_code == 200, catalog.text
                        assert original not in catalog.text
                        (item,) = catalog.json()["items"]
                        assert item["thread_id"] == thread and item["agent_id"] == agent
                        assert item["transport"] == ("local" if local else "nexus")
                        selection = {"agent_id": agent, "thread_id": thread}
                        initial = await enterprise.post("/history", json=selection)
                        assert initial.status_code == 200
                        assert [m["text"] for m in initial.json()["items"]] == [
                            "question-1",
                            reply + "1",
                        ]
                        payload = {"agent_id": agent, "thread_id": thread, "prompt": "question-2"}
                        assert (
                            await enterprise.post("/turn", json={**payload, "thread_id": "missing"})
                        ).status_code == 404
                        if os.environ.get("ENTERPRISE_TEST_SERVER"):
                            await _resume_in_browser(
                                Path(private), reply, item["transport"], engine, memory_mode
                            )
                        else:
                            response = await enterprise.post("/turn", json=payload)
                            assert "event: token_delta" in response.text, response.text
                            assert "event: run_completed" in response.text
                        stored = await enterprise.post("/history", json=selection)
                        assert [m["text"] for m in stored.json()["items"]] == [
                            "question-1",
                            reply + "1",
                            "question-2",
                            reply + "2",
                        ]
                        grants.write_text("[]")
                        assert (
                            await enterprise.post("/history", json=selection)
                        ).status_code == 403
                        assert (await enterprise.post("/turn", json=payload)).status_code == 403
                        assert (
                            await enterprise.post("/memory", json={**selection, "op": "list"})
                        ).status_code == 403
                    assert (
                        server.services.repos.acp_repo.resolve(agent, thread, owner).session_id
                        == original
                    )
                assert not Path(socket).exists()
            assert len(requests) == 2
            assert "question-1" in json.dumps(requests[-1]["messages"])


@asynccontextmanager
async def _workstation(directory: Path, transport: str):
    """Run the compiled Go loopback harness and built Enterprise workstation."""
    import secrets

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
            yield page
            await browser.close()
    finally:
        (directory / "done").touch()
        assert await asyncio.wait_for(process.wait(), timeout=5) == 0


async def _resume_in_browser(
    directory: Path, reply: str, transport: str, engine: str, memory_mode: str
) -> None:
    async with _workstation(directory, transport) as page:
        await page.get_by_text(reply + "1", exact=True).wait_for(timeout=8000)
        await page.get_by_label("傳送訊息").fill("question-2", timeout=8000)
        await page.get_by_role("button", name="傳送", exact=True).click()
        await page.get_by_text(reply + "2", exact=True).wait_for(timeout=65000)
        await page.get_by_text("已完成", exact=True).wait_for(timeout=5000)
        await page.reload()
        await page.get_by_text(reply + "2", exact=True).wait_for(timeout=8000)
        assert await page.get_by_text(reply + "1", exact=True).count() == 1
        assert await page.get_by_text(reply + "2", exact=True).count() == 1
        if memory_mode != "skip":
            await page.get_by_text("原生記憶", exact=True).click()
            await page.get_by_role("button", name="讀取目錄").click()
        if memory_mode == "read":
            await page.get_by_role("button", name="login.md").click(timeout=20000)
            await page.get_by_text("operator-memory-fixture", exact=True).wait_for(timeout=20000)
        elif memory_mode == "unsupported":
            await page.get_by_text("此執行引擎未提供原生記憶管理，仍可繼續對話。").wait_for(
                timeout=20000
            )
            assert await page.get_by_role("button", name="login.md").count() == 0
        elif engine == "deepagent":
            assert await page.get_by_text("原生記憶", exact=True).count() == 0


@pytest.mark.skipif(
    not (os.getenv("MOSSWORK_TEST_SCODE_PATH") and os.getenv("ENTERPRISE_TEST_SERVER")),
    reason="Needs installed SudoCode, Go loopback harness and Enterprise workstation",
)
@pytest.mark.parametrize("runtime", ["local", "cohost", "managed"])
async def test_native_decisions_and_stop(tmp_mosswork_home, tmp_path, monkeypatch, runtime):
    home = tmp_mosswork_home
    local = runtime == "local"
    if local:
        monkeypatch.setattr(
            "octop.infra.native_host.stdio.which", lambda _: os.environ["MOSSWORK_TEST_SCODE_PATH"]
        )
    elif not os.getenv(
        "MOSSWORK_TEST_COHOST_PATH" if runtime == "cohost" else "MOSSWORK_TEST_NEXUS_DAEMON"
    ):
        pytest.skip("Requires isolated Nexus runtime")
    requests = []
    reply = "Local stream reply " if local else "isolated-result-"

    def tool(_):
        if len(requests) in (2, 4) or (not local and len(requests) == 6):
            return "write_file", {"path": f"review-{len(requests)}.txt", "content": "approved"}
        return None

    write_mosswork_config(home)
    async with serve_http((model_app if local else provider)(requests, tool=tool)) as url:
        if local:
            profile = home / "profile"
            write_profile(profile, url)
            node = nullcontext(None)
        else:
            node = managed_runtime(
                tmp_path / "node", engine="sudocode", cohost=runtime == "cohost", url=url
            )
        with node as live:
            if live is not None:
                profile = live.profile
            async with mosswork_client(home, patch_llm=False) as (client, server):
                await bootstrap_admin(client, home)
                owner = server.services.user_repo.get_by_username("admin").id
                agent = register_acp_agent(
                    server.services.repos,
                    owner,
                    "Ops",
                    profile,
                    transport="stdio" if local else "nexus",
                )
            with tempfile.TemporaryDirectory(dir="/tmp") as private:
                directory = Path(private)
                (directory / "owners.json").write_text(
                    json.dumps([{"tenant": 4, "user": 9, "owner": owner, "agents": [agent]}])
                )
                monkeypatch.setenv("MOSSWORK_ACP_DIRECTORY", private)
                async with mosswork_client(home, patch_llm=False) as (client, server):
                    auth = await auth_header(client)
                    thread = (
                        await client.post(f"/api/agents/{agent}/threads", headers=auth)
                    ).json()["thread_id"]
                    await ws_chat_turn(client, agent, auth, thread_id=thread, text="initial turn")
                    repo = server.services.repos.acp_repo
                    original = repo.resolve(agent, thread, owner)
                    assert original.session_id
                    async with _workstation(directory, "local" if local else "nexus") as page:

                        async def read_result(number):
                            name = f"review-{number}.txt"
                            if live is None:
                                files = list(home.rglob(name))
                                if not files:
                                    return None
                                (file,) = files
                                return file.read_bytes()
                            root = "workspace" if runtime == "managed" else f"workspaces/{thread}"
                            path = f"/agents/operator-acp/{root}/{name}"
                            return await asyncio.to_thread(live.read, path)

                        async def send(text):
                            await page.get_by_label("傳送訊息").fill(text)
                            await page.get_by_role("button", name="傳送", exact=True).click()

                        for number, answer in [(3, "僅允許一次"), (5, "拒絕這次")]:
                            await send("check decision")
                            panel = page.get_by_label("確認操作")
                            await panel.wait_for(timeout=40000)
                            assert await read_result(number - 1) is None
                            assert f"review-{number - 1}.txt" in await panel.inner_text()
                            assert await panel.get_by_role("button").count() == 4
                            await panel.get_by_role("button", name=answer, exact=True).click()
                            await page.get_by_text(reply + str(number), exact=True).wait_for(
                                timeout=40000
                            )
                            await page.get_by_text("已完成", exact=True).wait_for(timeout=5000)
                            assert await read_result(2) == b"approved"
                            assert await read_result(4) is None
                        await send("hold-turn")
                        # Exercise cancellation both mid-stream and during a pending decision.
                        if local:
                            await page.get_by_text(reply + "6", exact=True).wait_for(timeout=15000)
                        else:
                            await page.get_by_label("確認操作").wait_for(timeout=40000)
                            assert (
                                "review-6.txt" in await page.get_by_label("確認操作").inner_text()
                            )
                        await page.get_by_role("button", name="停止", exact=True).click()
                        await page.get_by_text("執行已停止").wait_for(timeout=10000)
                        assert await read_result(6) is None
                        assert await read_result(2) == b"approved"
                        assert repo.resolve(agent, thread, owner) == original
