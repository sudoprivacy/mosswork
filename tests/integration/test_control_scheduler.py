import asyncio
import os
import uuid
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from octop.config import DatabaseConfig, MossworkConfig
from octop.infra.cron.control import ControlDelivery, ControlScheduler
from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import PostgresPool
from octop.infra.db.services import build_shared_services
from octop.infra.utils.bounded_io import BoundedIO
from octop.infra.utils.paths import PathLayout
from tests.support.postgresql import requires_postgresql

pytestmark = [requires_postgresql, pytest.mark.postgresql]


async def test_two_controls_only_one_schedules_and_survivor_takes_over(monkeypatch):
    url = os.environ["MOSSWORK_TEST_DATABASE_URL"]
    server = SimpleNamespace(
        config=SimpleNamespace(database=SimpleNamespace(postgresql_conninfo=lambda: url))
    )
    first, second = ControlScheduler(server), ControlScheduler(server)
    first_ready, second_ready = asyncio.Event(), asyncio.Event()

    async def hold(event, check):
        await check()
        event.set()
        await asyncio.Future()

    monkeypatch.setattr(first, "_lead", lambda check, reserve: hold(first_ready, check))
    monkeypatch.setattr(second, "_lead", lambda check, reserve: hold(second_ready, check))
    first_task = asyncio.create_task(first.serve())
    second_task = None
    try:
        await asyncio.wait_for(first_ready.wait(), 5)
        second_task = asyncio.create_task(second.serve())
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(second_ready.wait(), 0.3)
        first_task.cancel()
        with suppress(asyncio.CancelledError):
            await first_task
        await asyncio.wait_for(second_ready.wait(), 5)
    finally:
        for task in (first_task, second_task):
            if task is not None:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task


async def test_pg_same_occurrence_claimed_only_by_instance_owner(tmp_path):
    from tests.integration.test_postgresql_control_plane import _reset_public_schema

    db = PostgresPool(os.environ["MOSSWORK_TEST_DATABASE_URL"])
    io = BoundedIO()
    try:
        _reset_public_schema(db)
        run_migrations(db)
        services = build_shared_services(db=db, config=MossworkConfig(), paths=PathLayout(tmp_path))
        repo = services.execution_repo
        repo.configure_topology({"worker-a": "http://a", "worker-b": "http://b"})
        repo.enable_placements()
        repo.register("worker-b", "incarnation-b", "worker")
        owner = services.user_repo.create(username="admin", role="admin")
        agent = uuid.uuid4().hex
        services.agent_repo.create(agent_id=agent, user_id=owner, name="source")
        services.thread_repo.insert(
            thread_id="thread",
            agent_id=agent,
            user_id=owner,
            channel_type="dashboard",
            session_key="key",
        )
        services.session_repo.upsert(
            thread_id="thread",
            agent_id=agent,
            user_id=owner,
            channel_type="dashboard",
            session_key="key",
            chat_type="dm",
        )
        server = SimpleNamespace(
            services=services,
            management_io=io,
            employee_resources=SimpleNamespace(authorize=AsyncMock()),
        )
        submitter = ControlDelivery(server, AsyncMock())
        occurrence = (
            "job",
            "2026-12-04T09:00:00+00:00",
            agent,
            "key",
            owner,
            {"mode": "proactive", "session_key": "key"},
        )
        first, second = await asyncio.gather(
            submitter._submit(*occurrence), submitter._submit(*occurrence)
        )
        assert first["run_id"] == second["run_id"]
        repo.register("worker-a", "incarnation-a", "worker")
        assert repo.claim("worker-a", "incarnation-a") is None
        assert repo.claim("worker-b", "incarnation-b")["run_id"] == first["run_id"]
        assert repo.claim("worker-b", "incarnation-b") is None
    finally:
        await io.drain()
        db.close()


async def test_control_clock_queues_date_job_without_a_primary_worker(tmp_path, monkeypatch):
    from tests.integration.test_postgresql_control_plane import _reset_public_schema

    url = os.environ["MOSSWORK_TEST_DATABASE_URL"]
    monkeypatch.delenv("MOSSWORK_IM_URL", raising=False)
    config = MossworkConfig(database=DatabaseConfig(driver="postgresql", url=url))
    paths = PathLayout(tmp_path)
    db = PostgresPool(url)
    io = BoundedIO()
    scheduler = None
    try:
        _reset_public_schema(db)
        run_migrations(db)
        services = build_shared_services(db=db, config=config, paths=paths)
        repo = services.execution_repo
        repo.configure_topology({"worker-a": "http://a", "worker-b": "http://b"})
        repo.enable_placements()
        repo.register("worker-b", "boot", "worker")
        owner = services.user_repo.create(username="admin", role="admin")
        services.agent_repo.create(agent_id="agent", user_id=owner, name="Expert")
        services.thread_repo.insert(
            thread_id="base",
            agent_id="agent",
            user_id=owner,
            channel_type="dashboard",
            session_key="session",
        )
        services.session_repo.upsert(
            thread_id="base",
            agent_id="agent",
            user_id=owner,
            channel_type="dashboard",
            session_key="session",
            chat_type="dm",
        )
        at = (datetime.now(UTC) + timedelta(seconds=2)).isoformat()
        services.cron_repo.create(
            cron_id="job",
            name="test",
            agent_id="agent",
            user_id=owner,
            session_key="session",
            prompt="hello",
            trigger="date:" + at,
            fresh_thread=True,
        )
        server = SimpleNamespace(
            services=services,
            config=config,
            paths=paths,
            management_io=io,
            app_runtime=SimpleNamespace(),
            employee_resources=SimpleNamespace(authorize=AsyncMock()),
        )
        scheduler = asyncio.create_task(ControlScheduler(server).serve())
        async with asyncio.timeout(10):
            while not (queued := await io.run(repo.scheduled, "job", at)):
                await asyncio.sleep(0.1)
        assert queued["thread_id"] != "base"
        assert services.session_repo.get("session").thread_id == "base"
        run = repo.claim("worker-b", "boot")
        assert run["run_id"] == queued["run_id"]
        repo.transition(run["run_id"], "worker-b", "boot", run["token"], "completed")
        async with asyncio.timeout(5):
            while (await io.run(services.cron_repo.get, "job")).last_status != "ok":
                await asyncio.sleep(0.1)
    finally:
        if scheduler is not None:
            scheduler.cancel()
            with suppress(asyncio.CancelledError):
                await scheduler
        await io.drain()
        db.close()
