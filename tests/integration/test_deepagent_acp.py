"""Primary WS -> isolated ACP child -> actual Harness graph -> local provider."""

import asyncio
import json

import pytest

from octop.infra.agents.acp_chat import register_acp_agent
from octop.infra.native_host.stdio import stdio_chat
from tests.support.app import mosswork_client, write_mosswork_config
from tests.support.auth import auth_header, bootstrap_admin
from tests.support.http import serve_http, ws_chat_turn
from tests.support.sudocode_loopback import model_app


def profile_at(path, url):
    assert url.startswith("http://127.0.0.1:")
    path.mkdir(parents=True)
    config = {
        "providers": [
            {
                "id": "fixture",
                "protocol": "anthropic",
                "base_url": url,
                "api_key": "fixture",
                "models": [{"id": "claude-sonnet-4-5"}],
            }
        ],
        "default_model": "fixture/claude-sonnet-4-5",
    }
    (path / "deepagent.json").write_text(json.dumps(config))
    return path


async def test_deepagent_reopens_checkpoint_only(tmp_path):
    requests = []
    workspace = tmp_path / "runtime" / "workspace"
    async with serve_http(model_app(requests)) as url:
        profile = profile_at(tmp_path / "profile", url)
        resume = None
        for turn in (1, 2):
            async with stdio_chat(profile, workspace, resume, engine="deepagent") as (chat, sid):
                assert resume is None or sid == resume
                resume = sid
                chunks = [frame async for frame in chat.stream(f"question-{turn}", asyncio.Event())]
                assert (
                    "".join(f["content"] for f in chunks if f["type"] == "token")
                    == f"Local stream reply {turn}"
                )
        assert len(requests) == 2
        history = json.dumps(requests[-1]["messages"])
        assert "question-1" in history and "Local stream reply 1" in history
        with pytest.raises(Exception, match="Invalid params|Invalid Params|Internal error"):
            async with stdio_chat(profile, workspace, "missing", engine="deepagent"):
                pytest.fail("unknown checkpoint was accepted")
        assert len(requests) == 2


async def test_deepagent_primary_dashboard(tmp_mosswork_home):
    requests = []
    home = tmp_mosswork_home
    write_mosswork_config(home)
    async with serve_http(model_app(requests)) as url:
        profile = profile_at(home / "profile", url)
        async with mosswork_client(home, patch_llm=False) as (client, setup):
            await bootstrap_admin(client, home)
            owner = setup.services.user_repo.get_by_username("admin").id
            aid = register_acp_agent(
                setup.services.repos, owner, "Deep", profile, engine="deepagent"
            )
        async with mosswork_client(home, patch_llm=False) as (client, server):
            auth = await auth_header(client)
            rows = (await client.get("/api/agents?scope=mine", headers=auth)).json()
            agent = next(row for row in rows if row["agent_id"] == aid)
            assert agent["chat_engine"] == "deepagent" and agent["chat_input"] == "text"
            tid = (await client.post(f"/api/agents/{aid}/threads", headers=auth)).json()[
                "thread_id"
            ]
            frames = await ws_chat_turn(client, aid, auth, thread_id=tid, text="first")
            assert (
                "".join(f["content"] for f in frames if f["type"] == "token")
                == "Local stream reply 1"
            ), frames
            assert server.services.repos.acp_repo.resolve(aid, tid, owner).session_id
            assert len(requests) == 1
