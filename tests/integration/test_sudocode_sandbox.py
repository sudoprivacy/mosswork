"""The monolith keeps local ACP inside its provisioned sandbox under Docker isolation."""

import asyncio
import os
import socket
import sys
import tempfile
from pathlib import Path

import pytest

from octop.infra.agents.acp_chat import register_acp_agent
from octop.infra.native_host.stdio import local_endpoint
from tests.support.app import mosswork_client, write_mosswork_config
from tests.support.auth import auth_header, bootstrap_admin
from tests.support.http import ws_chat_turn

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="Unix domain sockets required")


async def test_private_socket_restarts_and_refuses_host_fallback(tmp_mosswork_home, monkeypatch):
    home = tmp_mosswork_home
    monkeypatch.setenv("MOSSWORK_AGENT_ISOLATION", "docker")
    monkeypatch.setattr("octop.infra.native_host.stdio.which", lambda _: pytest.fail("host spawn"))
    write_mosswork_config(home)
    driver = Path(__file__).parents[1] / "support" / "stdio_sudocode.py"

    async def serve(listener):
        for _ in range(2):
            conn, _ = await asyncio.get_running_loop().sock_accept(listener)
            with conn:
                conn.setblocking(True)
                child = await asyncio.create_subprocess_exec(
                    sys.executable,
                    str(driver),
                    stdin=conn,
                    stdout=conn,
                    env={**os.environ, "SUDO_CODE_CONFIG_HOME": str(home)},
                )
                try:
                    assert await asyncio.wait_for(child.wait(), 20) == 0
                finally:
                    if child.returncode is None:
                        child.kill()
                        await child.wait()

    with tempfile.TemporaryDirectory(dir="/tmp") as folder:
        profile = Path(folder).resolve()
        with socket.socket(socket.AF_UNIX) as listener:
            listener.bind(str(profile / "acp.sock"))
            listener.listen()
            listener.setblocking(False)
            async with asyncio.TaskGroup() as tasks:
                worker = tasks.create_task(serve(listener))
                original = None
                tid = ""
                async with mosswork_client(home) as (client, server):
                    await bootstrap_admin(client, home)
                    owner = server.services.user_repo.get_by_username("admin").id
                    aid = register_acp_agent(server.services.repos, owner, "Sandbox", profile)
                for index in range(2):
                    async with mosswork_client(home) as (client, server):
                        auth = await auth_header(client)
                        if not index:
                            resp = await client.post(f"/api/agents/{aid}/threads", headers=auth)
                            tid = resp.json()["thread_id"]
                        frames = await asyncio.wait_for(
                            ws_chat_turn(client, aid, auth, thread_id=tid, text="hello"), 15
                        )
                        assert [f["content"] for f in frames if f["type"] == "token"] == [
                            "Native ",
                            "hello",
                        ]
                        binding = server.services.repos.acp_repo.resolve(aid, tid, owner)
                        if index:
                            assert binding.session_id == original
                        else:
                            original = binding.session_id
                await asyncio.wait_for(worker, 10)
        assert (home / "calls").read_text().count("session/load") == 1
        assert not (home / "native" / aid).exists()
        async with mosswork_client(home) as (client, _):
            frames = await ws_chat_turn(
                client, aid, await auth_header(client), thread_id=tid, text="fail"
            )
            assert any(f["type"] == "error" for f in frames)
        assert (home / "calls").read_text().count("session/prompt") == 2


def test_isolated_endpoint_rejects_direct_profile_symlink_and_wrong_type(monkeypatch):
    monkeypatch.setenv("MOSSWORK_AGENT_ISOLATION", "docker")
    with tempfile.TemporaryDirectory(dir="/tmp") as folder, socket.socket(socket.AF_UNIX) as sock:
        profile = Path(folder).resolve()
        endpoint = profile / "acp.sock"
        endpoint.touch()
        with pytest.raises(ValueError):
            local_endpoint(profile)
        endpoint.unlink()
        sock.bind(str(profile / "other"))
        endpoint.symlink_to("other")
        with pytest.raises(ValueError):
            local_endpoint(profile)
        (profile / "sudocode.json").write_text("{}")
        endpoint.unlink()
        with pytest.raises(ValueError):
            local_endpoint(profile)
