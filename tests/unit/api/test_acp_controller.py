"""Owner isolation, live decisions and cancellation over the actual private listener."""

import json
import os
import socket
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest

from octop.api.acp_controller import Controller, _grants
from octop.infra.db.repos.acp import AcpPlacement, Conversation

requires_unix = pytest.mark.skipif(os.name != "posix", reason="Unix controller socket")

TARGET = {"agent_id": "agent", "thread_id": "thread"}
HEADERS = {"X-Enterprise-Tenant": "4", "X-Enterprise-User": "5"}


@asynccontextmanager
async def controller(*, archive=None):
    seen = []
    repos = MagicMock()
    repos.user_repo.get.return_value = SimpleNamespace(role="admin", disabled=False)
    repos.expert_assignment_repo.instance.return_value = None
    repos.acp_repo.resolve.return_value = Conversation(
        AcpPlacement("/profile", "a" * 64), "original"
    )

    async def stream(agent, request):
        prompt = request["dashboard_prompt"]
        assert prompt.owner == 8 and prompt.selection.conversation.session_id == "original"
        decision = await prompt.review("vault_use", "confirm update", ("reject_once", "allow_once"))
        seen.append(decision)
        reason = "cancelled" if prompt.selection.stop.is_set() else "end_turn"
        yield {"type": "acp_end", "reason": reason}

    def record(stream, **_kwargs):
        return stream

    gateway = SimpleNamespace(processor=SimpleNamespace(record_harness_turn=record))
    server = SimpleNamespace(
        services=SimpleNamespace(repos=repos),
        app_runtime=SimpleNamespace(
            agent_registry=SimpleNamespace(stream=stream), gateway=gateway, history_archive=archive
        ),
    )
    with tempfile.TemporaryDirectory(dir="/tmp") as root:
        grants = Path(root) / "owners.json"
        grants.write_text('[{"tenant":4,"user":5,"owner":8,"agents":["agent"]}]')
        private = Controller(server, Path(root))
        await private.start()
        transport = httpx.AsyncHTTPTransport(uds=str(private.path))
        try:
            async with httpx.AsyncClient(
                base_url="http://controller", transport=transport, headers=HEADERS
            ) as client:
                yield client, grants, seen
        finally:
            await private.close()


@requires_unix
@pytest.mark.parametrize("action", ["allow_once", "reject_once", "stop", "revoked"])
async def test_one_live_decision_per_owned_turn(action):
    async with controller() as (client, grants, seen):
        turn = {**TARGET, "prompt": "review"}
        async with client.stream("POST", "/turn", json=turn) as response:
            assert response.status_code == 200
            lines = response.aiter_lines()

            async def frame():
                name = await anext(lines)
                data = await anext(lines)
                assert await anext(lines) == ""
                return name, json.loads(data.removeprefix("data: "))

            event, started = await frame()
            assert event == "event: run_started"
            event, review = await frame()
            assert event == "event: tool_review"
            assert review["choices"] == ["reject_once", "allow_once"]
            assert (await client.post("/turn", json=turn)).status_code == 409
            choice = {**TARGET, "request_id": review["request_id"], "choice": "allow_once"}
            assert (
                await client.post("/decision", json=choice, headers={"X-Enterprise-Tenant": "9"})
            ).status_code == 403
            assert (
                await client.post("/decision", json={**choice, "thread_id": "other"})
            ).status_code == 409
            assert (
                await client.post("/decision", json={**choice, "choice": "allow_always"})
            ).status_code == 409
            if action == "revoked":
                grants.write_text("[]")
                assert (await client.post("/decision", json=choice)).status_code == 403
                assert not seen
                return
            if action == "stop":
                assert (
                    await client.post("/stop", json={**TARGET, "request_id": "old"})
                ).status_code == 409
                assert (await client.post("/stop", json={**TARGET, **started})).status_code == 200
                assert (await frame())[0] == "event: run_stopped"
                assert seen == [None]
            else:
                assert (
                    await client.post("/decision", json={**choice, "choice": action})
                ).status_code == 200
                assert (await frame())[0] == "event: tool_review_closed"
                assert (await frame())[0] == "event: run_completed"
                assert seen == [action]
            assert (await client.post("/decision", json=choice)).status_code == 409


def test_no_ambiguous_federation(tmp_path):
    path = tmp_path / "owners.json"
    path.write_text(
        '[{"tenant":4,"user":5,"owner":8,"agents":["agent"]},{"tenant":5,"user":6,"owner":8,"agents":["agent"]}]'
    )
    with pytest.raises(ValueError, match="Ambiguous"):
        _grants(path)


@requires_unix
async def test_restart_recovers_refused_socket_without_displacing_live_listener():
    server = SimpleNamespace(app_runtime=SimpleNamespace(agent_registry=MagicMock()))
    with tempfile.TemporaryDirectory(dir="/tmp") as root:
        path = Path(root)
        (path / "owners.json").write_text("[]")
        listener = Controller(server, path)
        listener.path.write_text("unrelated")
        with pytest.raises(FileExistsError):
            await listener.start()
        assert listener.path.read_text() == "unrelated"
        listener.path.unlink()
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as stale:
            stale.bind(str(listener.path))
            stale.listen()
            with pytest.raises(FileExistsError):
                await listener.start()
        await listener.start()
        try:
            with pytest.raises(BlockingIOError):
                await Controller(server, path).start()
            transport = httpx.AsyncHTTPTransport(uds=str(listener.path))
            async with httpx.AsyncClient(
                base_url="http://controller", transport=transport
            ) as client:
                assert (await client.get("/sessions")).status_code == 403
        finally:
            await listener.close()
        assert not listener.path.exists()


@requires_unix
async def test_history_rechecks_access_and_only_returns_display_text(monkeypatch):
    async with controller(archive=object()) as (client, grants, _):
        revoke = False

        async def page(_archive, _registry, agent, thread, *, limit, offset):
            assert (agent, thread, limit, offset) == ("agent", "thread", 50, 7)
            if revoke:
                grants.write_text("[]")
            return {
                "has_more": True,
                "messages": [
                    {"type": "tool", "data": {"content": "private-result"}},
                    {"type": "human", "data": {"content": "ask"}},
                    {
                        "type": "ai",
                        "data": {
                            "content": [
                                {"type": "thinking", "text": "private-thinking"},
                                {"type": "text", "text": "answer"},
                                {"type": "tool_use", "text": "private-args"},
                            ]
                        },
                    },
                ],
            }

        monkeypatch.setattr("octop.api.acp_controller.read_page", page)
        body = {**TARGET, "offset": 7}
        for field in ("transport", "owner", "session_id", "endpoint"):
            assert (await client.post("/history", json={**body, field: "other"})).status_code == 422
        assert (await client.post("/history", json=body)).json() == {
            "items": [{"role": "user", "text": "ask"}, {"role": "assistant", "text": "answer"}],
            "next_offset": 10,
        }
        revoke = True
        denied = await client.post("/history", json=body)
        assert denied.status_code == 403 and "answer" not in denied.text
