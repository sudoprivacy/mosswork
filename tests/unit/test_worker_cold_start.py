"""Worker lease, idle lifecycle and proactive care across a cold start."""

import asyncio
import json
import logging
import threading
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from octop.api.middleware.runtime_activity import RuntimeActivityMiddleware
from octop.api.routers.agents import agent_status
from octop.infra.db.repos.execution import ExecutionConflict
from octop.infra.db.repos.proactive_care_config import ProactiveCareConfig
from octop.infra.execution.gateway import GatewayExecution
from octop.infra.execution.service import current_execution
from octop.infra.proactive.scheduler import ProactiveCareScheduler
from tests.unit.test_runtime_shards import runtime
from tests.unit.test_runtime_shards import shards as shards


@pytest.mark.parametrize("outcome", ["success", "cancel", "fenced", "revoked"])
async def test_slow_runtime_keeps_lease_and_checks_authority_before_registration(
    shards, monkeypatch, outcome
):
    services, repo, users = shards
    user = users[0]
    agent = str(user)
    registry, service, _, _ = runtime(services, repo, user)
    previous = registry.get_row(agent).last_state
    # Use the actual heartbeat and lifecycle code. A short tick avoids sleeping
    # for an entire production lease in unit tests.
    monkeypatch.setattr("octop.infra.execution.service._HEARTBEAT_INTERVAL", 0.01)
    entered, renewed = asyncio.Event(), asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    record = repo.heartbeat
    active = SimpleNamespace(check=AsyncMock())

    def beat(*args):
        record(*args)
        if entered.is_set():
            loop.call_soon_threadsafe(renewed.set)

    def open_workspace(row):
        assert current_execution.get() is active
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(5)
        return object(), {}, [], "User"

    monkeypatch.setattr(registry, "_agent_runtime_bundle", open_workspace)
    monkeypatch.setattr(registry, "_post_start_agent", AsyncMock())
    monkeypatch.setattr(repo, "heartbeat", beat)
    await service.start_lease()
    token = current_execution.set(active)
    startup = asyncio.create_task(registry.start(agent))
    current_execution.reset(token)
    try:
        await asyncio.wait_for(renewed.wait(), 3)
        assert not startup.done() and service._accepting
        if outcome == "cancel":
            startup.cancel()
            await asyncio.sleep(0)
            assert registry._lifecycle_lock_for(agent).locked()
        elif outcome == "fenced":
            repo.drain(service.node, service.incarnation)
        elif outcome == "revoked":
            active.check.side_effect = ExecutionConflict("execution_cancel_requested")
        release.set()
        if outcome == "success":
            await startup
            assert registry.get_row(agent).last_state == "running"
            registry._harness_manager.acreate_agent.assert_awaited_once()
        else:
            with pytest.raises(
                asyncio.CancelledError if outcome == "cancel" else ExecutionConflict
            ):
                await startup
            assert registry.get_row(agent).last_state == previous
            registry._harness_manager.acreate_agent.assert_not_awaited()
    finally:
        release.set()
        await asyncio.gather(startup, return_exceptions=True)
        await service.close()
        await registry.shutdown()


async def test_lease_failure_rejects_inflight_claim_and_worker_requests(shards, monkeypatch):
    services, repo, users = shards
    registry, service, control, backend = runtime(services, repo, users[0])
    monkeypatch.setattr("octop.infra.execution.service._HEARTBEAT_INTERVAL", 0.01)
    started, finish = asyncio.Event(), asyncio.Event()

    async def channel(action, **kwargs):
        if action == "claim":
            started.set()
            await finish.wait()
            return {"run_id": "late"}
        if action == "heartbeat":
            await started.wait()
            raise ExecutionConflict("executor_fenced")

    service.node_channel = SimpleNamespace(request=channel, close=AsyncMock())
    service.handler = Mock()
    monkeypatch.setattr(service, "_execute", AsyncMock())
    await service.start()
    try:
        await asyncio.wait_for(service._loops[0], 2)
        finish.set()
        await asyncio.wait_for(service._loops[-1], 2)
        assert service.lease_lost and not service._accepting
        service._execute.assert_not_awaited()
        assert await control.reap() == []
        backend.hibernate.assert_not_called()
        with pytest.raises(ExecutionConflict, match="executor_fenced"):
            await registry.start(str(users[0]))
        app, send = AsyncMock(), AsyncMock()
        scope = {"type": "http", "method": "GET", "path": "/api/agents/x/status", "headers": []}
        await RuntimeActivityMiddleware(app, server=SimpleNamespace(runtime_shards=control))(
            scope, AsyncMock(), send
        )
        app.assert_not_awaited()
        assert send.await_args_list[0].args[0]["status"] == 503
    finally:
        finish.set()
        await service.close()
        await registry.shutdown()


async def test_status_polling_neither_wakes_nor_extends_idle_runtime(shards):
    services, repo, users = shards
    user = SimpleNamespace(id=users[0], is_admin=False)
    agent = str(user.id)
    registry, service, control, backend = runtime(services, repo, user.id)
    server = SimpleNamespace(
        app_runtime=SimpleNamespace(
            agent_registry=registry,
            gateway=SimpleNamespace(list_channels=lambda _: []),
            cron_manager=SimpleNamespace(list_by_agent=lambda _: []),
        )
    )
    try:
        await registry._harness_manager.acreate_agent(
            object(), agent_id=agent, init_workspace=False
        )
        registry.get_agent(agent).memory_maintenance_status = lambda: {"phase": "busy"}
        assert await control.reap() == []  # Actual use still updates last-used.
        old = time.monotonic() - 301
        registry.runtime_last_used[agent] = old
        for _ in range(3):
            status = await agent_status(agent, user, server)
            assert status["memory_maintenance"] == {"phase": "busy"}
            assert registry.runtime_last_used[agent] == old
        assert await control.reap() == [agent]
        backend.hibernate.assert_called_once_with(idle=True)
        assert (await agent_status(agent, user, server))["memory_maintenance"] is None
        assert agent not in registry.runtime_last_used
        registry._harness_manager.acreate_agent.assert_awaited_once()
    finally:
        await service.close()
        await registry.shutdown()


@pytest.mark.parametrize(
    "case",
    [
        "disabled",
        "session_changed",
        "memory_disabled",
        "outside_active_hours",
        "expired_window",
        "disabled_during_start",
        "valid",
    ],
)
async def test_proactive_receipt_rechecks_eligibility_before_cold_start(
    shards, monkeypatch, case, caplog
):
    services, repo, users = shards
    user = users[0]
    agent = str(user)
    registry, service, _, _ = runtime(services, repo, user)
    now = datetime(2026, 10, 1, 2, 30, tzinfo=UTC)  # 10:30 in Asia/Shanghai

    class LocalClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    monkeypatch.setattr("octop.infra.proactive.scheduler.datetime", LocalClock)
    cfg = ProactiveCareConfig(
        agent_id=agent,
        enabled=case != "disabled",
        active_hours_start="11:00" if case == "outside_active_hours" else "09:00",
        active_hours_end="12:00",
    )
    configs = services.repos.proactive_care_config_repo
    configs.upsert(cfg)
    if case == "memory_disabled":
        services.agent_repo.update_config(
            agent, config_json=json.dumps({"memory": {"memory_enabled": False}})
        )
    if case != "session_changed":
        services.session_repo.upsert(
            session_key=agent,
            agent_id=agent,
            user_id=user,
            channel_type="dashboard",
            chat_type="private",
            thread_id=agent,
        )

    async def open_runtime(_):
        if case == "disabled_during_start":
            cfg.enabled = False
            configs.upsert(cfg)

    care = SimpleNamespace(_run=AsyncMock())
    scheduler = ProactiveCareScheduler(
        care_service=care,
        config_repo=configs,
        session_repo=services.session_repo,
        agent_repo=services.agent_repo,
        user_repo=services.user_repo,
        default_timezone="Asia/Shanghai",
    )
    monkeypatch.setattr(registry, "start", AsyncMock(side_effect=open_runtime))
    registry._runtime_config_dirty.add(agent)
    monkeypatch.setattr(registry, "_reload_agent", AsyncMock())
    server = SimpleNamespace(
        app_runtime=SimpleNamespace(
            agent_registry=registry,
            proactive_scheduler=scheduler,
            gateway=SimpleNamespace(processor=Mock()),
        ),
        employee_resources=SimpleNamespace(authorize=AsyncMock()),
    )
    GatewayExecution(server, service)
    repo.submit(
        user=user,
        agent=agent,
        thread=agent,
        operation="cron",
        key="care",
        request={"mode": "proactive", "session_key": agent},
    )
    run = repo.claim(service.node, service.incarnation)
    run["created_at"] = int(
        (now - timedelta(days=1 if case == "expired_window" else 0)).timestamp()
    )
    try:
        with caplog.at_level(logging.INFO, logger="octop.infra.execution.gateway"):
            await service._execute(run)
        assert repo.get(run["run_id"])["state"] == "completed"
        assert repo.active(agent) is None
        if case in {"valid", "disabled_during_start"}:
            registry.start.assert_awaited_once()
        else:
            registry._reload_agent.assert_not_awaited()
            registry.start.assert_not_awaited()
            assert f"reason={case}" in caplog.text
        if case == "valid":
            care._run.assert_awaited_once_with(agent, agent)
        else:
            care._run.assert_not_awaited()
    finally:
        await service.close()
        await registry.shutdown()
