"""The production chat path through controller IPC and the authenticated mailbox adapter."""

import asyncio

import pytest

from octop.infra.agents.acp_chat import register_acp_agent
from tests.support.app import mosswork_client, write_mosswork_config
from tests.support.auth import auth_header, bootstrap_admin
from tests.support.http import chat_ws_path, ws_chat_turn, ws_connect
from tests.support.nexus_chat import write_nexus_profile


@pytest.fixture(
    params=[("", False), ("docker", False), ("docker", True)],
    ids=["direct", "isolated", "cohost"],
)
async def remote(tmp_mosswork_home, monkeypatch, request):
    isolation, cohost = request.param
    monkeypatch.setenv("MOSSWORK_AGENT_ISOLATION", isolation)
    home = tmp_mosswork_home
    write_mosswork_config(home)
    profile = home / "remote"
    write_nexus_profile(profile, cohost=cohost)
    async with mosswork_client(home) as (client, server):
        await bootstrap_admin(client, home)
        owner = server.services.user_repo.get_by_username("admin").id
        aid = register_acp_agent(
            server.services.repos, owner, "Remote SudoCode", profile, transport="nexus"
        )
    return home, profile, aid, owner


async def test_remote_chat_restart_and_cancel(remote):
    home, profile, aid, owner = remote
    async with mosswork_client(home) as (client, server):
        auth = await auth_header(client)
        tid = (await client.post(f"/api/agents/{aid}/threads", headers=auth)).json()["thread_id"]
        frames = await asyncio.wait_for(
            ws_chat_turn(client, aid, auth, thread_id=tid, text="one"), 12
        )
        assert [f["content"] for f in frames if f["type"] == "token"] == ["Remote ", "one"], frames
        binding = server.services.repos.acp_repo.resolve(aid, tid, owner)
        assert binding.session_id
    (profile / "agent.pem").write_text("renewed")
    async with mosswork_client(home) as (client, server):
        auth = await auth_header(client)
        async with (
            asyncio.timeout(12),
            ws_connect(client._mosswork_app, chat_ws_path(aid, auth)) as ws,
        ):
            await ws.send_json({"type": "user_turn", "text": "wait", "thread_id": tid})
            while (frame := await ws.receive_json())["type"] != "token":
                assert frame["type"] not in {"done", "error"}, frame
            r = await client.post(f"/api/agents/{aid}/threads/{tid}/cancel", headers=auth)
            assert r.json()["requested"]
            await ws.drain_turn()
        frames = await ws_chat_turn(client, aid, auth, thread_id=tid, text="three")
        assert [f["content"] for f in frames if f["type"] == "token"] == ["Remote ", "three"], (
            frames
        )
        assert server.services.repos.acp_repo.resolve(aid, tid, owner) == binding
        calls = (profile / "calls").read_text().splitlines()
        projects = [line for line in calls if line.startswith("project ")]
        if projects:
            assert projects == [f"project /agents/remote-engine/workspaces/{tid}"] * 3
        assert calls.count("start -") == 1 and calls.count("start " + binding.session_id) == 2
        assert calls.count("session/load") == 2 and calls.count("closed") == 3
        assert calls.count("session/cancel") == 1


@pytest.mark.parametrize(
    "fault",
    [
        "owner",
        "generation",
        "durable",
        "policy",
        "resume",
        "lost",
        "retarget",
        "policy-swap",
        "profile-swap",
    ],
)
async def test_no_replay_or_local_fallback(remote, fault):
    home, profile, aid, owner = remote
    async with mosswork_client(home) as (client, server):
        auth = await auth_header(client)
        tid = (await client.post(f"/api/agents/{aid}/threads", headers=auth)).json()["thread_id"]
        await ws_chat_turn(client, aid, auth, thread_id=tid, text="original")
        repo = server.services.repos.acp_repo
        binding = repo.resolve(aid, tid, owner)
        assert binding.session_id
        if fault == "retarget":
            (profile / "ca.pem").write_text("other authority")
        else:
            (profile / "fault").write_text(fault)
        frames = await asyncio.wait_for(
            ws_chat_turn(client, aid, auth, thread_id=tid, text="do not replay"), 12
        )
        assert any(f["type"] == "error" for f in frames), frames
        assert not any(f["type"] == "token" for f in frames)
        assert "node.invalid" not in str(frames) and str(profile) not in str(frames)
        assert repo.resolve(aid, tid, owner) == binding
        calls = (profile / "calls").read_text().splitlines()
        assert calls.count("release") == int(fault in {"owner", "resume"})
        assert calls.count("session/new") == 1
        assert calls.count("session/prompt") == 1 + int(fault == "lost")
        assert calls.count("start " + binding.session_id) == int(fault != "retarget")


async def test_cohost_substituted_transcript_is_never_bound(tmp_mosswork_home):
    home = tmp_mosswork_home
    write_mosswork_config(home)
    profile = home / "runtime"
    write_nexus_profile(profile, cohost=True)
    (profile / "fault").write_text("substitute-first")
    async with mosswork_client(home) as (client, setup):
        await bootstrap_admin(client, home)
        owner = setup.services.user_repo.get_by_username("admin").id
        aid = register_acp_agent(setup.services.repos, owner, "Cloud", profile, transport="nexus")
    async with mosswork_client(home) as (client, app):
        auth = await auth_header(client)
        tid = (await client.post(f"/api/agents/{aid}/threads", headers=auth)).json()["thread_id"]
        frames = await ws_chat_turn(client, aid, auth, thread_id=tid)
        assert any(frame["type"] == "error" for frame in frames)
        assert app.services.repos.acp_repo.resolve(aid, tid, owner).session_id is None
        calls = (profile / "calls").read_text().splitlines()
        assert calls.count("session/new") == 1
        assert "session/prompt" not in calls


async def test_remote_live_review_resolves_only_its_own_request(remote):
    home, _, aid, _ = remote
    async with mosswork_client(home) as (client, _server):
        auth = await auth_header(client)
        tid = (await client.post(f"/api/agents/{aid}/threads", headers=auth)).json()["thread_id"]
        url = chat_ws_path(aid, auth) + "&tool_review=1"
        async with asyncio.timeout(12), ws_connect(client._mosswork_app, url) as ws:
            await ws.send_json({"type": "user_turn", "text": "review", "thread_id": tid})
            while True:
                frame = await ws.receive_json()
                assert frame["type"] not in {"done", "error"}, frame
                if frame["type"] == "tool_review":
                    assert frame["tool"] == "Shell" and frame["input"] == "uname -m"
                    await ws.send_json(
                        {
                            "type": "tool_review_decision",
                            "thread_id": tid,
                            "review_id": frame["review_id"],
                            "approved": True,
                        }
                    )
                    break
            assert any(f.get("content") == "approved" for f in await ws.drain_turn())
