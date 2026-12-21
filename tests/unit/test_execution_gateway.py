from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from langchain.agents.middleware import ModelRequest
from langchain_core.messages import AIMessage, ToolMessage

from octop.infra.db.repos.threads import ThreadRepo
from octop.infra.execution.gateway import GatewayExecution
from octop.infra.execution.service import ExecutionService
from tests.unit.test_execution_service import setup as setup


@pytest.mark.parametrize("owned", [True, False])
async def test_cron_admission_validates_owner_before_allocating_fresh_thread(owned):
    from octop.infra.db.repos.execution import ExecutionConflict
    from tests.unit.cron.test_cron_delivery import _command

    command = _command(fresh_thread=True)
    server = Mock()
    server.employee_resources.authorize = AsyncMock()
    gateway = server.app_runtime.gateway
    gateway.require_session.return_value = SimpleNamespace(
        thread_id="old", user_id=command.user_id if owned else command.user_id + 1
    )
    gateway.thread_registry.reset_by_session_key = AsyncMock(return_value="new")
    service = Mock()
    service.io.run = AsyncMock(
        side_effect=[
            None,
            {"user_id": command.user_id, "agent_id": command.agent_id, "run_id": "run"},
            {"state": "completed"},
        ]
    )

    async def replay(*args, **kwargs):
        yield {}

    service.replay = replay
    adapter = GatewayExecution(server, service)
    if owned:
        await adapter.cron(command)
        gateway.thread_registry.reset_by_session_key.assert_awaited_once_with(command.session_key)
        assert service.io.run.await_args_list[1].kwargs["thread"] == "new"
    else:
        with pytest.raises(ExecutionConflict, match="thread_not_owned"):
            await adapter.cron(command)
        gateway.thread_registry.reset_by_session_key.assert_not_awaited()
        assert service.io.run.await_count == 1


async def test_sandbox_preflight_denial_has_failed_receipt_and_releases_thread(setup):
    from octop.infra.db.repos.execution import ExecutionConflict
    from octop.infra.db.repos.users import UserRepo
    from tests.unit.db.test_execution import submit

    pool, repo, user = setup
    registry = SimpleNamespace(
        uses_managed_backend_for=lambda _: False,
        start=AsyncMock(side_effect=ExecutionConflict("sandbox_memory_exhausted")),
        cancel_stream=Mock(),
        _mosswork_harness_or_none=lambda _: None,
        call=AsyncMock(),
    )
    server = SimpleNamespace(
        services=SimpleNamespace(user_repo=UserRepo(pool)),
        employee_resources=SimpleNamespace(authorize=AsyncMock()),
        app_runtime=SimpleNamespace(
            agent_registry=registry, gateway=SimpleNamespace(processor=SimpleNamespace())
        ),
    )
    service = ExecutionService(repo, node="worker", incarnation="boot1", role="worker")
    GatewayExecution(server, service)
    run = submit(repo, user)
    await service.start()
    try:
        events = [event async for event in service.replay(run["run_id"], user=user)]
        assert repo.get(run["run_id"])["state"] == "failed"
        assert repo.active("one") is None
        frames = [frame for event in events for frame in event["payload"].get("frames", [])]
        assert frames[0]["code"] == "SANDBOX_MEMORY_EXHAUSTED"
        assert frames[0]["retry_after"] == 5
        from moss_gateway.models import MessageEvent

        assert MessageEvent.model_validate(frames[0]).error == frames[0]["message"]
        registry.call.assert_not_called()
    finally:
        await service.close()


@pytest.mark.parametrize("origin_field", [None, "request_id", "source_request_id"])
async def test_steer_continuation_gets_a_new_execution_key(setup, origin_field):
    from moss_gateway.models import InboundMessage, TextContent

    from octop.infra.gateway.steer import SteerCoordinator
    from octop.infra.gateway.ws.ws_channel import _continuation_inbound
    from octop.infra.utils.error_context import execution_request_id
    from tests.unit.db.test_execution import fence

    _, repo, user = setup
    server = Mock()
    server.app_runtime.agent_registry.get_row.return_value = SimpleNamespace(user_id=user)
    server.app_runtime.gateway.processor.hitl_coordinator = None
    server.employee_resources.authorize = AsyncMock()
    service = ExecutionService(repo, node="worker", incarnation="boot1", role="worker")
    adapter = GatewayExecution(server, service)
    metadata = {"client_request_id": "first-key", "thread_id": "one"}
    if origin_field:
        metadata[origin_field] = "ui-request"
    expected = "ui-request" if origin_field else "first-key"
    original = InboundMessage(
        channel_id="dashboard",
        channel_type="dashboard",
        tenant_id="expert",
        content=[TextContent(text="first")],
        metadata=metadata,
    )
    steer = SteerCoordinator()
    steer.begin_turn("one")
    steer.remember_context("one", original.metadata)
    assert steer.continuation_metadata("one") == metadata
    continuation = _continuation_inbound(original, text="continue")
    followup = _continuation_inbound(continuation, text="continue again")
    assert original.metadata == metadata
    for message in (continuation, followup):
        assert message.metadata["source_request_id"] == message.metadata["request_id"] == expected
        assert message.metadata["thread_id"] == "one"
    assert len({m.metadata["client_request_id"] for m in (original, continuation, followup)}) == 3

    run_ids = set()
    try:
        for message in (original, continuation, followup):
            run = await adapter.admit(message, mode="dashboard")
            retry = await adapter.admit(message, mode="dashboard")
            assert retry["run_id"] == run["run_id"]
            if message is continuation:
                # A worker retrying the pre-merge payload only carries source_request_id.
                previous_format = message.model_copy(deep=True)
                previous_format.metadata.pop("request_id")
                retried = await adapter.admit(previous_format, mode="dashboard")
                assert retried["run_id"] == run["run_id"]
            claimed = repo.claim("worker", "boot1")
            assert claimed["run_id"] == run["run_id"]
            assert claimed["request_key"] == message.metadata["client_request_id"]
            assert execution_request_id(claimed["request_key"], claimed["request_json"]) == expected
            repo.transition(*fence(claimed), "completed")
            run_ids.add(run["run_id"])
        assert len(run_ids) == 3
    finally:
        await service.close()


@pytest.mark.parametrize(
    ("stream_end", "expected"),
    [("last", 7), ("openai-trailer", 7), ("partial", None), ("empty", None), ("error-receipt", 7)],
)
async def test_interrupted_model_stream_settles_only_final_usage(setup, stream_end, expected):
    from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
    from langchain_core.messages import AIMessageChunk
    from langchain_core.outputs import ChatGenerationChunk

    from octop.infra.agents.middleware.execution_budget import ExecutionBudgetMiddleware
    from octop.infra.execution.service import ActiveExecution, current_execution
    from tests.unit.db.test_execution import submit

    class BrokenStream(FakeMessagesListChatModel):
        async def _astream(self, messages, **kwargs):
            usage = {"input_tokens": 4, "output_tokens": 3, "total_tokens": 7}
            if stream_end == "openai-trailer":
                yield ChatGenerationChunk(
                    message=AIMessageChunk(
                        content="", response_metadata={"model_provider": "openai"}
                    ),
                    generation_info={"finish_reason": "stop"},
                )
            if stream_end in {"last", "openai-trailer", "partial"}:
                yield ChatGenerationChunk(
                    message=AIMessageChunk(
                        content="",
                        usage_metadata=usage,
                        chunk_position="last" if stream_end == "last" else None,
                    )
                )
            error = ValueError("interrupted stream")
            if stream_end == "error-receipt":
                error.body = {"usage": usage}
            raise error

    pool, repo, user = setup
    submit(repo, user)
    run = repo.claim("worker", "boot1")
    service = ExecutionService(repo, node="worker", incarnation="boot1", role="worker")
    token = current_execution.set(ActiveExecution(service, run))
    request = ModelRequest(model=BrokenStream(responses=[]), messages=[], tools=[])

    async def handler(request):
        async for _ in request.model.astream("hello"):
            pass

    try:
        with pytest.raises(ValueError, match="interrupted stream"):
            await ExecutionBudgetMiddleware().awrap_model_call(request, handler)
        with pool.connect() as conn:
            row = conn.execute(
                "SELECT state, actual FROM execution_reservations WHERE run_id=?", (run["run_id"],)
            ).fetchone()
        assert tuple(row) == ("unknown" if expected is None else "settled", expected)
    finally:
        current_execution.reset(token)
        await service.close()


async def test_model_budget_settles_usage_and_keeps_unknown_requests_reserved(setup):
    from octop.infra.agents.middleware.execution_budget import ExecutionBudgetMiddleware
    from octop.infra.execution.service import (
        ActiveExecution,
        ExecutionConflict,
        current_execution,
    )
    from tests.unit.db.test_execution import submit

    _, repo, user = setup
    repo.configure(running=2, models=1, queued=8, user_queued=4)
    submit(repo, user)
    run = repo.claim("worker", "boot1")
    service = ExecutionService(repo, node="worker", incarnation="boot1", role="worker")
    token = current_execution.set(ActiveExecution(service, run))
    middleware = ExecutionBudgetMiddleware()
    request = ModelRequest(model=SimpleNamespace(model_name="test"), messages=[], tools=[])
    response = SimpleNamespace(
        result=[
            AIMessage(
                content="ok",
                usage_metadata={"input_tokens": 2, "output_tokens": 1, "total_tokens": 3},
            )
        ]
    )
    success = AsyncMock(return_value=response)
    failure = AsyncMock(side_effect=OSError("response lost"))
    try:
        assert await middleware.awrap_model_call(request, success) is response
        assert success.call_args.args[0].model_settings["max_tokens"] == 8192
        assert repo.reconciliation(run["run_id"])["models"] == []
        with pytest.raises(OSError, match="response lost"):
            await middleware.awrap_model_call(request, failure)
        assert repo.reconciliation(run["run_id"])["models"][0]["state"] == "unknown"
        with pytest.raises(ExecutionConflict, match="model_capacity_exceeded"):
            await middleware.awrap_model_call(request, failure)
        assert failure.await_count == 1
        # A retry middleware returning a fallback answer must not hide the lost
        # provider result and make its reservation impossible to reconcile.
        with pytest.raises(ExecutionConflict, match="model_result_unconfirmed"):
            repo.transition(*ActiveExecution(service, run).fence, "completed")
        repo.transition(*ActiveExecution(service, run).fence, "unknown")
        assert repo.active("one")["state"] == "unknown"
    finally:
        current_execution.reset(token)
        await service.io.drain()


async def test_durable_call_preserves_tool_messages_and_deduplicates(setup):
    pool, repo, _ = setup
    calls = []

    async def call(agent, request):
        calls.append(request)
        assert request["messages"][0].tool_calls[0]["id"] == "tool-call"
        assert request["messages"][1].tool_call_id == "tool-call"
        assert request["messages"][1].artifact == {"file": "result.txt"}
        return {"ok": True}

    registry = SimpleNamespace(
        uses_managed_backend_for=lambda _: False,
        call=call,
        cancel_stream=Mock(),
        _mosswork_harness_or_none=lambda _: object(),
    )
    server = SimpleNamespace(
        services=SimpleNamespace(thread_repo=ThreadRepo(pool)),
        employee_resources=SimpleNamespace(authorize=AsyncMock()),
        app_runtime=SimpleNamespace(
            agent_registry=registry, gateway=SimpleNamespace(processor=SimpleNamespace())
        ),
    )
    service = ExecutionService(repo, node="worker", incarnation="boot1", role="worker")
    adapter = GatewayExecution(server, service)
    request = {
        "thread_id": "one",
        "client_request_id": "same-call",
        "messages": [
            AIMessage(
                content="",
                tool_calls=[
                    {"name": "write_file", "args": {"path": "result.txt"}, "id": "tool-call"}
                ],
            ),
            ToolMessage(content="saved", tool_call_id="tool-call", artifact={"file": "result.txt"}),
        ],
    }
    await service.start()
    try:
        first = [frame async for frame in adapter.manager_stream("expert", request, call=True)]
        second = [frame async for frame in adapter.manager_stream("expert", request, call=True)]
        assert first == second == [{"type": "execution.result", "result": {"ok": True}}]
        assert len(calls) == 1
    finally:
        await service.close()


async def test_claimed_turn_waits_for_idle_sandbox_reclamation_before_any_model(setup):
    from octop.infra.db.repos.execution import ExecutionConflict

    pool, repo, _ = setup
    start = AsyncMock(side_effect=[ExecutionConflict("sandbox_memory_exhausted"), None])
    call = AsyncMock(return_value={"ok": True})
    reap = AsyncMock(return_value=["old-idle-expert"])
    registry = SimpleNamespace(
        uses_managed_backend_for=lambda _: False,
        start=start,
        call=call,
        cancel_stream=Mock(),
        runtime_shards=SimpleNamespace(reap=reap),
    )
    server = SimpleNamespace(
        services=SimpleNamespace(thread_repo=ThreadRepo(pool)),
        employee_resources=SimpleNamespace(authorize=AsyncMock()),
        app_runtime=SimpleNamespace(
            agent_registry=registry, gateway=SimpleNamespace(processor=SimpleNamespace())
        ),
    )
    service = ExecutionService(repo, node="worker", incarnation="boot1", role="worker")
    adapter = GatewayExecution(server, service)
    await service.start()
    try:
        frames = [
            frame
            async for frame in adapter.manager_stream(
                "expert",
                {"thread_id": "one", "messages": [], "client_request_id": "capacity-wait"},
                call=True,
            )
        ]
        assert frames == [{"type": "execution.result", "result": {"ok": True}}]
        assert start.await_count == 2 and reap.await_count == 1
        assert call.await_count == 1
        assert repo.active("one") is None
    finally:
        await service.close()
