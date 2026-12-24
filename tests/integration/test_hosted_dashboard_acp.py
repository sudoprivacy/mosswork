"""Rich dashboard through an independent worker with real graph and persistence."""

import json
import os
from unittest.mock import patch

from tests.support.app import mosswork_client, write_mosswork_config
from tests.support.auth import auth_header, bootstrap_admin, create_agent, seed_openai_provider
from tests.support.http import chat_ws_path, serve_http, ws_connect
from tests.support.managed_acp import provider


async def test_rich_dashboard_recovers_native_thread(tmp_mosswork_home, monkeypatch):
    home = tmp_mosswork_home
    write_mosswork_config(home)
    requests = []
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    async with serve_http(provider(requests)) as url:
        assert url.startswith("http://127.0.0.1:")
        async with mosswork_client(home, patch_llm=False) as (client, server):
            await bootstrap_admin(client, home)
            auth = await auth_header(client)
            await seed_openai_provider(client, auth, base_url=url + "/v1")
            aid = await create_agent(client, auth)
            resp = await client.post(f"/api/agents/{aid}/threads", headers=auth)
            resp.raise_for_status()
            tid = resp.json()["thread_id"]
        for n in (1, 2):
            async with mosswork_client(home, patch_llm=False) as (client, server):
                auth = await auth_header(client)
                registry = server.app_runtime.agent_registry
                assert registry.chat_capabilities(aid)["chat_input"] == "rich"
                with patch.object(
                    registry._harness_manager,
                    "stream",
                    side_effect=AssertionError("web engine executed"),
                ):
                    async with ws_connect(client._mosswork_app, chat_ws_path(aid, auth)) as ws:
                        text = f"existing-thread-{n}"
                        await ws.send_json(
                            {
                                "type": "user_turn",
                                "thread_id": tid,
                                "text": text,
                                "messages": [{"role": "user", "content": text}],
                            }
                        )
                        frames = await ws.drain_turn(timeout=75)
                    assert (
                        "".join(f["content"] for f in frames if f["type"] == "token")
                        == f"isolated-result-{n}"
                    ), frames
                child = registry._hosted_chats._process
                assert child.pid != os.getpid()
                assert len(requests) == n
            assert child.returncode == 0
        history = json.dumps(requests[1]["messages"])
        assert "existing-thread-1" in history and "isolated-result-1" in history
