import asyncio
from unittest.mock import AsyncMock

import httpx
import pytest

from octop.infra.db.repos.execution import ExecutionConflict
from octop.infra.execution.node_channel import NodeChannel


@pytest.fixture
def channel(tmp_path, monkeypatch):
    monkeypatch.setenv("MOSSWORK_NODE_TOKEN_FILE", str(tmp_path / "token"))
    return NodeChannel("https://control", "worker", "boot")


async def test_worker_retries_heartbeat_inside_confirmed_lease(channel, monkeypatch):
    send = AsyncMock(
        side_effect=[
            {},
            httpx.ReadTimeout("receipt lost"),
            {},
            ExecutionConflict("executor_fenced"),
        ]
    )
    monkeypatch.setattr(channel, "_send", send)
    await channel.request("register")
    initial_deadline = channel._renew_before
    await channel.request("heartbeat")
    assert channel._renew_before > initial_deadline
    with pytest.raises(ExecutionConflict, match="executor_fenced"):
        await channel.request("heartbeat")
    assert [call.args[0] for call in send.await_args_list] == [
        "register",
        "heartbeat",
        "heartbeat",
        "heartbeat",
    ]


async def test_unacknowledged_heartbeat_cannot_extend_lease(channel, monkeypatch):
    send = AsyncMock(side_effect=httpx.ReadTimeout("receipt lost"))
    monkeypatch.setattr(channel, "_send", send)
    initial_deadline = asyncio.get_running_loop().time() + 0.1
    channel._renew_before = initial_deadline
    with pytest.raises(TimeoutError):
        await channel.request("heartbeat")
    assert channel._renew_before == initial_deadline
    with pytest.raises(ExecutionConflict, match="executor_fenced"):
        await channel.request("heartbeat")
    send.assert_awaited_once_with("heartbeat")
