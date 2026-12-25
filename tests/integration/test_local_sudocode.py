"""The normal standalone chat socket talks directly to an operator-placed engine."""

import asyncio
import json
import os
import re
import sys
from pathlib import Path

import pytest

from octop.infra.agents.acp_chat import register_acp_agent
from tests.support.app import mosswork_client, write_mosswork_config
from tests.support.auth import (
    auth_header,
    bootstrap_admin,
    create_agent,
    create_user,
    seed_openai_provider,
)
from tests.support.fakes import FakeHarnessAgent
from tests.support.http import chat_ws_path, serve_http, ws_chat_turn, ws_connect, ws_token
from tests.support.nexus_chat import write_nexus_profile
from tests.support.sudocode_loopback import model_app, reviewed_skill_turn, write_profile


async def provision(home: Path, profile: Path, *, template: str | None = None) -> tuple[str, int]:
    write_mosswork_config(home)
    async with mosswork_client(home, patch_llm=False) as (client, server):
        await bootstrap_admin(client, home)
        owner = server.services.user_repo.get_by_username("admin").id
        aid = register_acp_agent(
            server.services.repos, owner, "Local SudoCode", profile, template=template
        )
        return aid, owner


@pytest.fixture
async def local_agent(tmp_mosswork_home, monkeypatch):
    home = tmp_mosswork_home
    profile = home / "profile"
    profile.mkdir(parents=True, exist_ok=True)
    (profile / "sudocode.json").write_text("{}")
    aid, owner = await provision(home, profile)

    driver = Path(__file__).parents[1] / "support" / "stdio_sudocode.py"
    create = asyncio.create_subprocess_exec

    async def spawn(executable, *args, **kwargs):
        assert args == ("--permission-mode", "read-only", "acp")
        assert "MOSSWORK_HOME" not in kwargs["env"]
        return await create(sys.executable, str(driver), **kwargs)

    monkeypatch.setattr("octop.infra.native_host.stdio.which", lambda _: sys.executable)
    monkeypatch.setattr("octop.infra.native_host.stdio.create_subprocess_exec", spawn)
    return home, profile, aid, owner


async def test_same_owner_switches_between_harness_local_and_remote_without_fallback(local_agent):
    home, profile, local, owner = local_agent
    remote_profile = home / "remote"
    write_nexus_profile(remote_profile)
    async with mosswork_client(home) as (client, server):
        auth = await auth_header(client)
        await seed_openai_provider(client, auth)
        deep = await create_agent(client, auth, name="Deep Agent")
        remote = register_acp_agent(
            server.services.repos, owner, "Remote", remote_profile, transport="nexus"
        )

    fake = FakeHarnessAgent(chunks=[{"type": "token", "node": "agent", "content": "Harness"}])
    async with mosswork_client(home, fake_agent=fake) as (client, server):
        auth = await auth_header(client)
        rows = (await client.get("/api/agents?scope=mine", headers=auth)).json()
        engines = {row["agent_id"]: row.get("chat_engine") for row in rows}
        assert engines[deep] == "deepagent"
        locations = {row["agent_id"]: row.get("chat_location") for row in rows}
        assert locations[deep] == locations[local] == "local" and locations[remote] == "nexus"
        assert engines[local] == engines[remote] == "sudocode"
        registry = server.app_runtime.agent_registry
        for aid in (local, remote):
            assert registry.workspace_for_agent(aid) is None
            welcome = await client.get(f"/api/agents/{aid}/chat/welcome", headers=auth)
            welcome.raise_for_status()
            assert aid not in registry.runtime_last_used
        tids = {}
        for aid in (deep, local, remote):
            response = await client.post(f"/api/agents/{aid}/threads", headers=auth)
            response.raise_for_status()
            tids[aid] = response.json()["thread_id"]

        async def send(aid, text):
            return await ws_chat_turn(client, aid, auth, thread_id=tids[aid], text=text)

        def reply(frames):
            assert not any(frame["type"] == "error" for frame in frames)
            return "".join(f["content"] for f in frames if f["type"] == "token")

        assert reply(await send(deep, "first")) == "Harness"
        harness = server.app_runtime.agent_registry.get_agent(deep)
        first = harness.last_request
        assert first is not None
        left, right = await asyncio.gather(send(local, "left"), send(remote, "right"))
        assert reply(left) == "Native left"
        assert reply(right) == "Remote right"
        repo = server.services.repos.acp_repo
        local_id = repo.resolve(local, tids[local], owner).session_id
        remote_id = repo.resolve(remote, tids[remote], owner).session_id
        assert local_id and remote_id and local_id != remote_id

        (remote_profile / "ca.pem").write_text("wrong authority")
        failed = await send(remote, "must not move")
        assert any(frame["type"] == "error" for frame in failed)
        assert harness.last_request is first
        assert (profile / "calls").read_text().count("session/prompt") == 1
        assert (remote_profile / "calls").read_text().count("session/prompt") == 1
        assert reply(await send(deep, "again")) == "Harness"
        assert harness.last_request is not first
        assert reply(await send(local, "again")) == "Native again"
        assert repo.resolve(local, tids[local], owner).session_id == local_id


async def test_local_primary_chat_restores_and_refuses_replacement(local_agent):
    home, profile, aid, owner = local_agent
    async with mosswork_client(home) as (client, server):
        auth = await auth_header(client)
        agents = (await client.get("/api/agents?scope=mine", headers=auth)).json()
        agent = next(a for a in agents if a["agent_id"] == aid)
        assert agent["chat_engine"] == "sudocode"
        assert agent["state"] == "on_demand"
        status = await client.get(f"/api/agents/{aid}/status", headers=auth)
        assert status.json()["state"] == agent["state"]
        tid = (await client.post(f"/api/agents/{aid}/threads", headers=auth)).json()["thread_id"]
        frames = await ws_chat_turn(client, aid, auth, thread_id=tid, text="first")
        assert [f["content"] for f in frames if f["type"] == "token"] == ["Native ", "first"], (
            frames
        )
        original = server.services.repos.acp_repo.resolve(aid, tid, owner)
        assert original.session_id
    async with mosswork_client(home) as (client, server):
        auth = await auth_header(client)
        frames = await ws_chat_turn(client, aid, auth, thread_id=tid, text="second")
        assert [f["content"] for f in frames if f["type"] == "token"] == ["Native ", "second"], (
            frames
        )
        assert server.services.repos.acp_repo.resolve(aid, tid, owner) == original
        history = await client.get(f"/api/agents/{aid}/threads/{tid}/history", headers=auth)
        assert history.status_code == 200, history.text
        assert "Native first" in history.text and "Native second" in history.text, history.text
        (profile / "fail").touch()
        failed = await ws_chat_turn(client, aid, auth, thread_id=tid, text="never send")
        assert any(f["type"] == "error" for f in failed), failed
        assert "private fixture failure" not in str(failed)
        calls = (profile / "calls").read_text()
        assert calls.count("session/new") == 1
        assert calls.count("session/load " + original.session_id) == 2
        assert calls.count("session/prompt") == 2


async def test_local_stop_and_owner_fencing(local_agent):
    home, profile, aid, owner = local_agent
    async with mosswork_client(home) as (client, server):
        auth = await auth_header(client)
        tid = (await client.post(f"/api/agents/{aid}/threads", headers=auth)).json()["thread_id"]
        async with ws_connect(client._mosswork_app, chat_ws_path(aid, auth)) as ws:
            await ws.send_json({"type": "user_turn", "text": "wait", "thread_id": tid})
            while (frame := await ws.receive_json())["type"] != "token":
                assert frame["type"] not in {"done", "error"}, frame
            result = await client.post(f"/api/agents/{aid}/threads/{tid}/cancel", headers=auth)
            assert result.json()["requested"], result.text
            await ws.drain_turn()
        repo = server.services.repos.acp_repo
        with pytest.raises(PermissionError):
            repo.resolve(aid, tid, owner + 1)
        with pytest.raises(PermissionError):
            repo.bind(aid, tid, owner, "other", placement=repo.resolve(aid, tid, owner).placement)
        frames = await ws_chat_turn(client, aid, auth, thread_id=tid, text="after")
        assert any(f.get("content") == "after" for f in frames), frames
        calls = (profile / "calls").read_text()
        assert calls.count("session/cancel") == 1
        assert calls.count("session/new") == 1


async def test_owner_and_profile_are_not_interchangeable(local_agent):
    home, profile, aid, owner = local_agent
    async with mosswork_client(home) as (client, server):
        auth = await auth_header(client)
        other = await create_user(client, auth, username="other-user")
        repos = server.services.repos
        with pytest.raises(ValueError, match="already assigned"):
            register_acp_agent(repos, owner, "Duplicate", profile)
        assert repos.acp_repo.placements().keys() == {aid}
        assert aid not in (await client.get("/api/agents?scope=mine", headers=other)).text
        denied = await client.post(f"/api/agents/{aid}/threads", headers=other)
        assert denied.status_code in {403, 404}
        assert not (profile / "calls").exists()
        tids = [
            (await client.post(f"/api/agents/{aid}/threads", headers=auth)).json()["thread_id"]
            for _ in range(2)
        ]
        await asyncio.gather(
            *(ws_chat_turn(client, aid, auth, thread_id=thread, text=thread) for thread in tids)
        )
        sessions = [repos.acp_repo.resolve(aid, tid, owner).session_id for tid in tids]
        assert all(sessions) and len(set(sessions)) == 2


async def test_missing_approval_policy_prevents_input_on_create_and_resume(local_agent):
    home, profile, aid, _ = local_agent
    async with mosswork_client(home) as (client, _):
        auth = await auth_header(client)
        tid = (await client.post(f"/api/agents/{aid}/threads", headers=auth)).json()["thread_id"]
        marker = profile / "no-policy"
        for new in (True, False):
            marker.touch()
            frames = await ws_chat_turn(client, aid, auth, thread_id=tid, text="should fail")
            assert any(f["type"] == "error" for f in frames)
            calls = (profile / "calls").read_text()
            assert calls.count("session/prompt") == (0 if new else 1)
            marker.unlink()
            if new:
                await ws_chat_turn(client, aid, auth, thread_id=tid, text="accepted")
        assert "session/load" in calls and calls.count("session/setPermissionMode") == 3


async def test_web_turn_cannot_grant_native_permission(local_agent):
    home, profile, aid, _ = local_agent
    async with mosswork_client(home) as (client, _server):
        auth = await auth_header(client)
        tid = (await client.post(f"/api/agents/{aid}/threads", headers=auth)).json()["thread_id"]
        async with ws_connect(client._mosswork_app, chat_ws_path(aid, auth)) as ws:
            await ws.send_json(
                {
                    "type": "user_turn",
                    "thread_id": tid,
                    "text": "attempt",
                    "hitl_policy": {"mode": "allow_all"},
                }
            )
            frames = await ws.drain_turn()
            assert any(frame["type"] == "error" for frame in frames)
        assert not (profile / "calls").exists()
        frames = await asyncio.wait_for(
            ws_chat_turn(client, aid, auth, thread_id=tid, text="permission"), 10
        )
        assert any(frame.get("content") == "declined" for frame in frames)


async def test_review_is_bound_to_the_original_socket_session_and_turn(local_agent):
    home, _, aid, _ = local_agent
    async with mosswork_client(home) as (client, _server):
        auth = await auth_header(client)
        tid = (await client.post(f"/api/agents/{aid}/threads", headers=auth)).json()["thread_id"]
        url = chat_ws_path(aid, auth) + "&tool_review=1"
        async with (
            ws_connect(client._mosswork_app, url) as origin,
            ws_connect(client._mosswork_app, url) as other,
        ):

            async def ask():
                await origin.send_json(
                    {"type": "user_turn", "thread_id": tid, "text": "permission"}
                )
                while True:
                    frame = await origin.receive_json(timeout=5)
                    assert frame["type"] not in {"done", "error"}, frame
                    if frame["type"] == "tool_review":
                        assert frame["input"] == "uname -m"
                        assert frame["thread_id"] == tid
                        return {
                            "type": "tool_review_decision",
                            "thread_id": tid,
                            "review_id": frame["review_id"],
                            "approved": True,
                        }

            first = await ask()
            await other.send_json(first)
            await other.send_json({"type": "ping"})
            assert (await other.receive_json())["type"] == "pong"
            await origin.send_json({**first, "thread_id": "foreign"})
            await origin.send_json({**first, "approved": "true"})
            assert any(f.get("content") == "declined" for f in await origin.drain_turn())
            second = await ask()
            assert first != second
            await origin.send_json({**first, "approved": False})
            await origin.send_json(second)
            assert any(f.get("content") == "approved once" for f in await origin.drain_turn())
            for text in ["foreign", "persistent"]:
                await origin.send_json({"type": "user_turn", "thread_id": tid, "text": text})
                assert any(f.get("content") == "declined" for f in await origin.drain_turn())
            history = await client.get(f"/api/agents/{aid}/threads/{tid}/history", headers=auth)
            assert history.status_code == 200
            assert "uname -m" not in history.text and first["review_id"] not in history.text


async def test_misrouted_update_aborts_without_disclosing_content(local_agent):
    home, profile, aid, _ = local_agent
    async with mosswork_client(home) as (client, _server):
        auth = await auth_header(client)
        tid = (await client.post(f"/api/agents/{aid}/threads", headers=auth)).json()["thread_id"]
        frames = await asyncio.wait_for(
            ws_chat_turn(client, aid, auth, thread_id=tid, text="wrong-session"), 10
        )
        assert any(frame["type"] == "error" for frame in frames)
        assert "foreign text" not in str(frames)
        assert (profile / "calls").read_text().count("session/prompt") == 1


@pytest.mark.skipif(
    os.environ.get("MOSSWORK_TEST_LOCAL_SCODE") != "1",
    reason="opt-in with an installed SudoCode binary",
)
async def test_real_local_sudocode(tmp_mosswork_home):
    requests = []
    home = tmp_mosswork_home
    async with serve_http(model_app(requests)) as url:
        profile = home / "profile"
        write_profile(profile, url)
        aid, _ = await provision(home, profile)
        async with mosswork_client(home, patch_llm=False) as (client, server):
            auth = await auth_header(client)
            tid = (await client.post(f"/api/agents/{aid}/threads", headers=auth)).json()[
                "thread_id"
            ]
            for index in (1, 2):
                frames = await ws_chat_turn(client, aid, auth, thread_id=tid, text=f"probe-{index}")
                chunks = [f["content"] for f in frames if f["type"] == "token"]
                assert "".join(chunks) == f"Local stream reply {index}", (frames, len(requests))
                assert len(chunks) >= 2
            assert len(requests) == 2
            transcript = json.dumps(requests[-1]["messages"])
            assert "probe-1" in transcript and "Local stream reply 1" in transcript


@pytest.mark.skipif(
    os.environ.get("MOSSWORK_RUN_BROWSER_ACCEPTANCE") != "1"
    or os.environ.get("MOSSWORK_TEST_LOCAL_SCODE") != "1",
    reason="Built dashboard, Chromium and installed SudoCode required",
)
async def test_browser_sudocode_primary(tmp_mosswork_home):
    from playwright.async_api import async_playwright, expect

    home = tmp_mosswork_home
    traffic = []
    async with serve_http(model_app(traffic)) as endpoint:
        profile = home / "profile"
        write_profile(profile, endpoint)
        aid, uid = await provision(home, profile)
        remote = home / "remote"
        write_nexus_profile(remote)
        async with mosswork_client(home) as (_, setup):
            rid = register_acp_agent(
                setup.services.repos, uid, "Remote SudoCode", remote, transport="nexus"
            )
        async with (
            mosswork_client(home, patch_llm=False) as (client, server),
            serve_http(client._mosswork_app) as origin,
            async_playwright() as pw,
        ):
            auth = await auth_header(client)
            browser = await pw.chromium.launch(
                channel=os.environ.get("MOSSWORK_TEST_CHROMIUM_CHANNEL")
            )
            page = await browser.new_page(locale="en-US")
            await page.add_init_script(
                f"localStorage.setItem('auth_token', {json.dumps(ws_token(auth))});"
            )
            page.set_default_timeout(15000)
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            try:
                await page.goto(f"{origin}/chat")
                await page.get_by_text("Local SudoCode", exact=True).first.click()
                await expect(page.get_by_text("SudoCode", exact=True).first).to_be_visible()
                editor = page.locator("textarea:visible").first

                async def send(text):
                    await editor.fill(text)
                    await editor.press("Enter")

                await send("first-question")
                await expect(
                    page.get_by_text("Local stream reply 1", exact=False).first
                ).to_be_visible(timeout=20000)
                thread = page.url.rstrip("/").split("/")[-1]
                original = server.services.repos.acp_repo.resolve(aid, thread, uid)
                assert original.session_id
                await page.reload()
                await expect(
                    page.get_by_text("Local stream reply 1", exact=False).first
                ).to_be_visible()
                await send("hold-turn")
                await expect(
                    page.get_by_text("Local stream reply 2", exact=False).first
                ).to_be_visible()
                await page.get_by_role(
                    "button", name=re.compile(r"^(Stop|停止|停止生成)$", re.I)
                ).first.click()
                await send("follow-up")
                await expect(
                    page.get_by_text("Local stream reply 3", exact=False).first
                ).to_be_visible(timeout=20000)
                assert len(traffic) == 3
                assert "first-question" in json.dumps(traffic[-1]["messages"])
                assert original == server.services.repos.acp_repo.resolve(aid, thread, uid)
                await page.goto(f"{origin}/chat")
                await page.get_by_text("Remote SudoCode", exact=True).first.click()
                await send("remote-question")
                await expect(
                    page.get_by_text("Remote remote-question", exact=False).first
                ).to_be_visible()
                remote_thread = page.url.rstrip("/").split("/")[-1]
                repo = server.services.repos.acp_repo
                other = repo.resolve(rid, remote_thread, uid)
                assert other.session_id and other.session_id != original.session_id
                await page.reload()
                await expect(
                    page.get_by_text("Remote remote-question", exact=False).first
                ).to_be_visible()
                await send("wait")
                await expect(page.get_by_text("Remote", exact=True).first).to_be_visible()
                await page.get_by_role(
                    "button", name=re.compile(r"^(Stop|停止|停止生成)$", re.I)
                ).first.click()
                await send("remote-follow-up")
                await expect(
                    page.get_by_text("Remote remote-follow-up", exact=False).first
                ).to_be_visible()
                assert repo.resolve(rid, remote_thread, uid) == other
                assert (remote / "calls").read_text().count("session/cancel") == 1
                assert len(traffic) == 3
                assert not errors
            finally:
                await browser.close()


@pytest.mark.parametrize("choice", ["allow_always", "reject_always"])
async def test_session_permission_follows_exact_native_call(local_agent, choice):
    home, _, aid, _ = local_agent
    async with mosswork_client(home) as (client, _):
        auth = await auth_header(client)
        tid = (await client.post(f"/api/agents/{aid}/threads", headers=auth)).json()["thread_id"]
        async with ws_connect(
            client._mosswork_app, chat_ws_path(aid, auth) + "&tool_review=1"
        ) as ws:
            for text, answer, expected in [
                ("permission", choice, choice),
                ("permission", None, choice),
                ("different", "reject_once", "decline"),
                ("different", "invented", "declined"),
            ]:
                await ws.send_json({"type": "user_turn", "thread_id": tid, "text": text})
                answered = False
                observed = []
                while True:
                    frame = await ws.receive_json(timeout=5)
                    if frame["type"] == "tool_review":
                        assert not answered and answer
                        assert set(frame["choices"]) == {
                            "allow_once",
                            "reject_once",
                            "allow_always",
                            "reject_always",
                        }
                        answered = True
                        await ws.send_json(
                            {
                                "type": "tool_review_decision",
                                "thread_id": tid,
                                "review_id": frame["review_id"],
                                "choice": answer,
                            }
                        )
                    if frame.get("content"):
                        observed.append(frame["content"])
                    if frame["type"] in ("done", "error"):
                        break
                assert answered == bool(answer)
                assert expected in observed


@pytest.mark.skipif(os.environ.get("MOSSWORK_TEST_LOCAL_SCODE") != "1", reason="Needs SudoCode")
async def test_original_conversation_tracks_template_without_replacing_prefix(
    tmp_mosswork_home, monkeypatch
):
    from octop.infra.agents.experts.catalog import ExpertCatalog

    home = tmp_mosswork_home
    traffic = []
    async with serve_http(model_app(traffic)) as url:
        profile = home / "profile"
        write_profile(profile, url)
        aid, uid = await provision(home, profile, template="sudoapi-ops")
        async with mosswork_client(home, patch_llm=False) as (client, server):
            auth = await auth_header(client)
            tid = (await client.post(f"/api/agents/{aid}/threads", headers=auth)).json()[
                "thread_id"
            ]
            repo = server.services.repos
            base = ExpertCatalog.role_text
            previous = None
            for i in range(4):
                if i == 2:
                    monkeypatch.setattr(
                        ExpertCatalog, "role_text", lambda self, name: base(self, name) + " REV_B"
                    )
                if i == 3:
                    repo.agent_repo.update_config(aid, template_name=None)
                frames = await ws_chat_turn(client, aid, auth, thread_id=tid, text=f"turn {i}")
                assert any(f["type"] == "token" for f in frames), frames
                assert "MerlionToken" not in str(frames)
                request = traffic[-1]
                assert request["system"] == traffic[0]["system"]
                assert request["tools"] == traffic[0]["tools"]
                assert "MerlionToken" not in str(request["system"])
                current = repo.acp_repo.resolve(aid, tid, uid).session_id
                assert current and previous in (None, current)
                previous = current
                content = str(request["messages"])
                assert content.count("MerlionToken") == (1 if i < 2 else 2)
                assert content.count("REV_B") == int(i >= 2)
                assert ("No active MossWork role" in content) == (i == 3)


async def test_missing_context_capability_fails_before_sending_a_role_turn(local_agent):
    home, profile, aid, _ = local_agent
    async with mosswork_client(home) as (client, server):
        server.services.repos.agent_repo.update_config(aid, template_name="sudoapi-ops")
        auth = await auth_header(client)
        tid = (await client.post(f"/api/agents/{aid}/threads", headers=auth)).json()["thread_id"]
        frames = await ws_chat_turn(client, aid, auth, thread_id=tid, text="never send")
        assert any(f["type"] == "error" for f in frames)
        assert "session/prompt" not in (profile / "calls").read_text()


@pytest.mark.skipif(
    os.environ.get("MOSSWORK_NATIVE_MEMORY") != "1", reason="SudoCode with memory management"
)
async def test_native_memory_to_reviewed_skill_and_live_revocation(tmp_mosswork_home):
    home = tmp_mosswork_home
    traffic = []
    selected = []

    def tool(request):
        if selected:
            return selected.pop()
        return None

    async with serve_http(model_app(traffic, tool=tool)) as url:
        profile = home / "profile"
        write_profile(profile, url)
        aid, owner = await provision(home, profile, template="sudoapi-ops")
        async with mosswork_client(home, patch_llm=False) as (client, server):
            auth = await auth_header(client)
            peer = await create_user(client, auth, username="second_owner")

            async def memory(op, **data):
                response = await client.post(
                    f"/api/agents/{aid}/memory/documents", headers=auth, json=dict(op=op, **data)
                )
                assert response.status_code == 200, response.text
                return response.json()

            assert (await memory("list"))["kind"] == "unbound"
            tid = (await client.post(f"/api/agents/{aid}/threads", headers=auth)).json()[
                "thread_id"
            ]
            await ws_chat_turn(client, aid, auth, thread_id=tid, text="before publishing")
            assert len(traffic) == 1
            sid = server.services.repos.acp_repo.resolve(aid, tid, owner).session_id
            folder = (
                server.services.paths.root / "native" / aid / "workspace" / ".nexus/sudocode/memory"
            )
            folder.mkdir(parents=True, exist_ok=True)
            file = folder / "login.md"
            file.write_text("private-fixture-input")
            (folder / "alias.md").symlink_to(file)
            route = f"/api/agents/{aid}/memory/documents"
            assert (await client.post(route, headers=peer, json={"op": "list"})).status_code in (
                403,
                404,
            )
            assert (
                await client.post(route, headers=auth, json={"op": "read", "id": "../escape.md"})
            ).status_code == 422
            assert "login.md" in (await memory("list")).get("ids", [])
            assert (await memory("read", id="alias.md"))["kind"] == "unavailable"
            doc = await memory("read", id=file.name)
            assert doc["content"] == file.read_text()
            changed = await memory(
                "replace", id=file.name, revision=doc["revision"], content="observed-private-fact"
            )
            assert (
                file.read_text() == "observed-private-fact"
                and changed["revision"] != doc["revision"]
            )
            assert (await memory("delete", id=file.name, revision=doc["revision"]))[
                "kind"
            ] == "conflict"
            assert (
                await memory("replace", id=file.name, revision=doc["revision"], content="stale")
            )["kind"] == "conflict"
            assert file.read_text() == "observed-private-fact" and len(traffic) == 1
            payload = {
                "id": file.name,
                "revision": changed["revision"],
                "template": "sudoapi-ops",
                "slug": "login-check",
                "version": "1.0.0",
                "description": "Troubleshoot a login",
                "procedure": "Review the callback origin. PROCEDURE_CONTENT",
                "verification": "Confirm the original session is bound.",
            }
            response = await client.post(
                f"/api/market/agents/{aid}/skill-proposals", headers=auth, json=payload
            )
            assert response.status_code == 200, response.text
            draft = response.json()
            assert draft["state"] == "submitted" and "observed-private-fact" not in str(draft)
            root = "/api/market/drafts/" + draft["draft_id"]
            diff = (await client.get(root + "/skill-diff", headers=auth)).json()
            assert "PROCEDURE_CONTENT" in diff["diff"] and "observed-private-fact" not in str(diff)
            assert (
                await client.post(
                    root + "/review",
                    headers=auth,
                    json={
                        "action": "publish",
                        "expected_sha256": diff["object_sha256"],
                        "reviewed_template": diff["target_template"],
                        "expected_version": diff["expected_version"],
                    },
                )
            ).status_code == 200
            repo = server.services.resource_market_repo
            version = repo.resource(draft["resource_id"])["recommended_version_id"]
            key = "host:login-check@" + version

            selected.append(key)
            assert await reviewed_skill_turn(client, aid, auth, tid, "after approval", key)
            assert len(traffic) == 3
            assert key in str(traffic[1]["messages"]) and "PROCEDURE_CONTENT" not in str(
                traffic[1]["messages"]
            )
            assert "PROCEDURE_CONTENT" in str(traffic[2]["messages"][-1])
            assert (
                traffic[0]["system"] == traffic[2]["system"]
                and traffic[0]["tools"] == traffic[2]["tools"]
            )
            repo.listing(draft["resource_id"], False, owner)
            selected.append(key)
            await reviewed_skill_turn(client, aid, auth, tid, "after withdrawal", key)
            assert len(traffic) == 5
            assert str(traffic[3]["messages"]).count("Current shared skills: none") == 2
            assert "PROCEDURE_CONTENT" not in str(traffic[-1]["messages"][-1])
            assert traffic[0]["system"] == traffic[-1]["system"]
            assert sid == server.services.repos.acp_repo.resolve(aid, tid, owner).session_id
            assert (await memory("delete", id=file.name, revision=changed["revision"]))[
                "kind"
            ] == "deleted"
            assert not file.exists() and len(traffic) == 5


@pytest.mark.skipif(
    os.environ.get("MOSSWORK_RUN_BROWSER_ACCEPTANCE") != "1"
    or os.environ.get("MOSSWORK_NATIVE_MEMORY") != "1",
    reason="Requires the built dashboard and a native SudoCode with memory management",
)
async def test_browser_native_memory_and_proposal(tmp_mosswork_home):
    from playwright.async_api import async_playwright, expect

    home = tmp_mosswork_home
    traffic = []
    async with serve_http(model_app(traffic)) as url:
        profile = home / "profile"
        write_profile(profile, url)
        aid, owner = await provision(home, profile, template="sudoapi-ops")
        async with (
            mosswork_client(home, patch_llm=False) as (client, server),
            serve_http(client._mosswork_app) as origin,
            async_playwright() as pw,
        ):
            auth = await auth_header(client)
            tid = (await client.post(f"/api/agents/{aid}/threads", headers=auth)).json()[
                "thread_id"
            ]
            await ws_chat_turn(client, aid, auth, thread_id=tid, text="first turn")
            folder = (
                server.services.paths.root / "native" / aid / "workspace" / ".nexus/sudocode/memory"
            )
            folder.mkdir(parents=True, exist_ok=True)
            doc = folder / "login.md"
            doc.write_text("local observation")
            browser = await pw.chromium.launch(
                channel=os.environ.get("MOSSWORK_TEST_CHROMIUM_CHANNEL")
            )
            try:
                page = await browser.new_page(locale="en-US")
                page.set_default_timeout(18000)
                await page.add_init_script(
                    f"localStorage.setItem('auth_token',{json.dumps(ws_token(auth))});localStorage.setItem('mosswork:active-agent',{json.dumps(aid)});"
                )
                await page.goto(f"{origin}/personalization/memory")
                await expect(
                    page.get_by_text(re.compile(r"SudoCode local memory|SudoCode 本机记忆"))
                ).to_be_visible(timeout=25000)
                await page.get_by_role("combobox", name=re.compile("Memory files|记忆文件")).click()
                await page.locator("[title='login.md']:visible").last.click()
                editor = page.get_by_role("textbox", name="login.md")
                await expect(editor).to_have_value("local observation", timeout=20000)
                await editor.fill("private observation")
                await page.get_by_role("button", name=re.compile(r"Save|保\s*存")).last.click()
                await expect(
                    page.get_by_text(re.compile(r"File saved.|文件已保存。"))
                ).to_be_visible(timeout=20000)
                assert doc.read_text() == "private observation"
                await page.get_by_role(
                    "button", name=re.compile(r"Propose a shared skill|提议共享技能")
                ).click()
                dialog = page.get_by_role("dialog")
                assert "private observation" not in await dialog.inner_text()
                for label, value in [
                    (re.compile(r"Skill ID|技能标识"), "browser-login"),
                    (re.compile(r"When to use|何时使用"), "When callback fails"),
                    (re.compile(r"Procedure|通用步骤"), "Confirm the originating workspace."),
                    (re.compile(r"Verification|验证方法"), "Read the approval status."),
                ]:
                    await dialog.get_by_label(label).first.fill(value)
                async with page.expect_response(
                    lambda r: r.url.endswith("/skill-proposals")
                ) as submitted:
                    await dialog.get_by_role(
                        "button", name=re.compile(r"Submit for review|提交审核")
                    ).click()
                response = await submitted.value
                assert response.ok, response.status
                draft = await response.json()
                assert draft["state"] == "submitted"
                assert "private observation" not in json.dumps(draft)
                await page.goto(f"{origin}/resource-market")
                await page.get_by_role("button", name=re.compile("browser-login")).click()
                await page.get_by_role(
                    "tab", name=re.compile("Drafts and review|草稿与审核")
                ).click()
                approval = re.compile("Approve and publish|审核并发布")
                await page.get_by_role("button", name=approval).click()
                review = page.get_by_role("dialog", name=approval)
                await expect(review).to_contain_text("sudoapi-ops")
                await expect(review.locator("pre")).to_contain_text(
                    "Confirm the originating workspace."
                )
                assert "private observation" not in await review.inner_text()
                async with page.expect_response(
                    lambda r: r.url.endswith(f"/drafts/{draft['draft_id']}/review")
                ) as published:
                    await review.get_by_role("button", name=re.compile(r"Confirm|确\s*认")).click()
                assert (await published.value).ok
                assert server.services.resource_market_repo.resource(draft["resource_id"])[
                    "recommended_version_id"
                ]
                assert len(traffic) == 1
                assert server.services.repos.acp_repo.resolve(aid, tid, owner).session_id
            finally:
                await browser.close()
