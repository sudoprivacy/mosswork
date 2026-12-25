"""Boundary tests for real ACP messages, live consent and interrupted turns."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from acp.exceptions import RequestError
from acp.schema import TextContentBlock
from moss_harness.acp.server import HarnessACPAgent

from octop.infra.native_host.hosted import EXTENSION, prompt_params
from octop.infra.native_host.hosted_worker import DashboardAgent


def _interactive():
    async def stream(request):
        yield {"type": "token", "content": "go"}
        yield {"type": "token", "content": "go"}
        yield {
            "type": "hitl_required",
            "request": {
                "action_requests": [{"name": "read_file", "args": {"file": "report"}}],
                "review_configs": [
                    {"action_name": "read_file", "allowed_decisions": ["approve", "reject"]}
                ],
            },
        }

    async def resume(thread, decisions):
        yield {"type": "token", "content": decisions[0]["type"]}

    harness = SimpleNamespace(stream=stream, resume_hitl=Mock(side_effect=resume), cancel=Mock())
    agent = HarnessACPAgent(harness)
    conn = SimpleNamespace(session_update=AsyncMock(), request_permission=AsyncMock())
    agent.on_connect(conn)
    return agent, conn, harness


@pytest.mark.parametrize(
    ("decision", "expected"),
    [("allow_once", "approve"), ("allow_always", "reject"), ("reject_once", "reject")],
)
async def test_private_deep_review_only_allows_one_turn(decision, expected):
    agent, conn, harness = _interactive()
    sid = (await agent.new_session("/workspace")).session_id
    conn.request_permission.return_value = SimpleNamespace(
        outcome=SimpleNamespace(outcome="selected", option_id=decision)
    )
    await agent.prompt([TextContentBlock(type="text", text="inspect")], sid)
    assert [call.kwargs["update"].content.text for call in conn.session_update.await_args_list] == [
        "go",
        "go",
        expected,
    ]
    assert {opt.option_id for opt in conn.request_permission.await_args.kwargs["options"]} == {
        "allow_once",
        "reject_once",
    }
    harness.resume_hitl.assert_called_once_with(sid, [{"type": expected}])


async def test_cancel_during_permission_refuses_late_approval():
    agent, conn, harness = _interactive()
    sid = (await agent.new_session("/workspace")).session_id
    waiting, answered = asyncio.Event(), asyncio.Event()

    async def review(**kwargs):
        waiting.set()
        await answered.wait()
        return SimpleNamespace(outcome=SimpleNamespace(outcome="selected", option_id="allow_once"))

    conn.request_permission.side_effect = review
    task = asyncio.create_task(agent.prompt([TextContentBlock(type="text", text="inspect")], sid))
    await asyncio.wait_for(waiting.wait(), 2)
    with pytest.raises(RequestError):
        await agent.prompt([], sid)
    await agent.cancel(sid)
    answered.set()
    assert (await task).stop_reason == "cancelled"
    harness.cancel.assert_called_once_with(sid)
    harness.resume_hitl.assert_not_called()


async def _hosted():
    registry = Mock()
    registry.uses_managed_backend_for.return_value = False
    registry.ensure_dashboard_runtime = AsyncMock()
    repos = Mock()
    repos.thread_repo.get.return_value = SimpleNamespace(
        agent_id="a", user_id=1, channel_type="dashboard", execution_mode="server"
    )
    repos.agent_repo.get.return_value = SimpleNamespace(
        enabled=1, last_state="running", user_id=1, is_shared=False
    )
    repos.user_repo.get.return_value = SimpleNamespace(disabled=False, role="admin")
    repos.expert_assignment_repo.instance.return_value = None
    agent = DashboardAgent(registry, repos)
    agent.connection = AsyncMock()
    await agent(
        "initialize", {"protocolVersion": 1, "clientCapabilities": {"_meta": {EXTENSION: 1}}}, False
    )
    scope = {"agent": "a", "user": 1, "turn": "t", "revision": 0}
    load = {"sessionId": "web", "cwd": "/", "mcpServers": [], "_meta": {EXTENSION: scope}}
    params = prompt_params(
        "web",
        {
            "agent_id": "a",
            "thread_id": "web",
            "user": "1",
            "source": "dashboard/chat",
            "messages": [{"role": "user", "content": "hello"}],
        },
        "t",
    )
    return agent, load, params


@pytest.mark.parametrize("change", ["user", "thread", "endpoint", "agent", "caller"])
async def test_execution_revalidates_on_prompt(change):
    agent, load, params = await _hosted()
    await agent("session/load", load, False)
    if change == "user":
        agent.repos.user_repo.get.return_value.disabled = True
    elif change == "thread":
        agent.repos.thread_repo.get.return_value.user_id = 2
    elif change == "endpoint":
        agent.registry.uses_managed_backend_for.return_value = True
    elif change == "agent":
        agent.repos.agent_repo.get.return_value.enabled = False
    else:
        params["_meta"][EXTENSION]["request"]["user"] = "2"
    with pytest.raises(RequestError):
        await agent("session/prompt", params, False)
    agent.registry.stream.assert_not_called()
    agent.registry.ensure_dashboard_runtime.assert_not_called()
    assert not agent._leases


async def test_only_matching_lease_can_cancel_and_approval_uses_original_thread():
    agent, load, params = await _hosted()
    await agent("session/load", load, False)
    with pytest.raises(RequestError):
        await agent(
            "session/cancel", {"sessionId": "web", "_meta": {EXTENSION: {"turn": "old"}}}, True
        )
    waiting, release = asyncio.Event(), asyncio.Event()

    async def resume(*args, **kwargs):
        waiting.set()
        await release.wait()
        yield {"type": "token", "content": "late"}

    agent.registry.resume_hitl.side_effect = resume
    params = prompt_params(
        "web",
        {"agent_id": "a", "thread_id": "web", "user": "1", "decisions": [{"type": "approve"}]},
        "t",
    )
    task = asyncio.create_task(agent("session/prompt", params, False))
    await asyncio.wait_for(waiting.wait(), 2)
    await agent("session/cancel", load, True)
    release.set()
    assert (await task)["stopReason"] == "cancelled"
    agent.registry.cancel_stream.assert_called_once_with("a", "web")
    agent.registry.resume_hitl.assert_called_once_with("a", "web", [{"type": "approve"}], user_id=1)
    agent.connection.send_notification.assert_not_awaited()


def test_acp_owns_text_and_keeps_rich_shape():
    import json

    from langchain_core.messages import HumanMessage

    from octop.infra.native_host.hosted import restore_prompt

    messages = [
        HumanMessage(
            content=[
                {"type": "text", "text": "unique-first"},
                {"type": "image_url", "image_url": {"url": "attachment"}},
            ],
            additional_kwargs={"input": "rich"},
        ),
        {"role": "user", "content": "unique-second"},
    ]
    wire = prompt_params("web", {"messages": messages}, "one")
    assert "unique-" not in json.dumps(wire["_meta"])
    assert restore_prompt(wire)["messages"] == messages
    malformed = prompt_params("web", {"messages": messages}, "two")
    malformed["prompt"].pop()
    with pytest.raises(ValueError):
        restore_prompt(malformed)
