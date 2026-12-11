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

    monkeypatch.setattr(first, "_lead", lambda check, reserve, report: hold(first_ready, check))
    monkeypatch.setattr(second, "_lead", lambda check, reserve, report: hold(second_ready, check))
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


async def test_web_backup_plan_fires_on_control_and_archive_is_downloadable(tmp_path, monkeypatch):
    import json
    import secrets
    import shutil
    import tarfile
    from io import BytesIO

    import httpx

    from octop.api.control import build_control_app
    from octop.api.enterprise import build_web_app
    from octop.infra.execution.roles import ControlProcess, WebProcess
    from octop.infra.users.password import hash_password
    from tests.integration.test_postgresql_control_plane import _reset_public_schema
    from tests.support.auth import TEST_PASSWORD, auth_header

    if not shutil.which("pg_dump"):
        pytest.skip("pg_dump is required for archive verification")
    url = os.environ["MOSSWORK_TEST_DATABASE_URL"]
    monkeypatch.delenv("MOSSWORK_IM_URL", raising=False)
    web_home, control_home = tmp_path / "web", tmp_path / "control"
    for home in (web_home, control_home):
        home.mkdir()
        (home / "config.json").write_text(
            json.dumps({"database": {"driver": "postgresql", "url": url}})
        )
    db = PostgresPool(url)
    try:
        _reset_public_schema(db)
        run_migrations(db)
        services = build_shared_services(
            db=db, config=MossworkConfig(), paths=PathLayout(control_home)
        )
        services.settings_repo.set("execution.mode", "distributed-v1")
        for key in ("checkpoints_initialized", "sandbox_budget_initialized"):
            services.settings_repo.set("execution." + key, "1")
        services.execution_repo.enable_placements()
        services.secret_repo.get_or_create("jwt", lambda: secrets.token_bytes(32))
        services.user_repo.create(
            username="admin", role="admin", password_hash=hash_password(TEST_PASSWORD)
        )
    finally:
        db.close()
    web = WebProcess(web_home, node="web")
    control = ControlProcess(control_home)
    web._started = True
    await control.start()
    try:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda req: pytest.fail("backup contacted a worker")),
            mounts={"http://control": httpx.ASGITransport(app=build_control_app(control))},
        ) as upstream:
            app = build_web_app(
                web, "http://worker", control_url="http://control", runtime_client=upstream
            )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="https://site"
            ) as client:
                headers = await auth_header(client)
                api = "/api/admin/backup/auto"
                import psycopg

                status_url = "/api/admin/backup/status"
                async with await psycopg.AsyncConnection.connect(
                    url, autocommit=True, application_name="mosswork-backup/restore"
                ) as worker_session:
                    await worker_session.execute("SELECT pg_advisory_lock(724036)")
                    assert (await client.get(status_url, headers=headers)).json() == {
                        "busy": True,
                        "operation": "restore",
                    }
                    assert (await client.post(api + "/run", headers=headers)).status_code == 409
                assert (await client.get(status_url, headers=headers)).json() == {
                    "busy": False,
                    "operation": None,
                }
                settings = (await client.get(api, headers=headers)).json()
                assert settings["control_archives"] and not settings["include_workspaces"]
                body = {**settings, "auto_enabled": True, "schedule": "interval:3"}
                invalid = await client.put(
                    api, headers=headers, json={**body, "include_plugins": True}
                )
                assert invalid.status_code == 400
                assert (await client.put(api, headers=headers, json=body)).is_success
                async with asyncio.timeout(20):
                    while not (await client.get(api, headers=headers)).json()["scheduled"]:
                        await asyncio.sleep(0.1)
                    while not (
                        items := (await client.get(api + "/files", headers=headers)).json()["items"]
                    ):
                        await asyncio.sleep(0.1)
                await client.put(api, headers=headers, json={**body, "auto_enabled": False})
                archive = api + "/files/" + items[0]["name"]
                downloaded = await client.get(archive, headers=headers)
                downloaded.raise_for_status()
                with tarfile.open(fileobj=BytesIO(downloaded.content), mode="r:gz") as bundle:
                    assert any(
                        name.endswith(".dump") or name.endswith(".sql")
                        for name in bundle.getnames()
                    ), bundle.getnames()
                assert (await client.delete(archive, headers=headers)).status_code == 204
                assert (await client.get(archive, headers=headers)).status_code == 404
                assert not list(web.paths.backups_dir.glob("*.tar.gz"))
    finally:
        await control.stop()
        await web.stop()


def test_postgres_invite_request_is_leased_once_to_a_ready_worker(tmp_path):
    from tests.integration.test_postgresql_control_plane import _reset_public_schema

    db = PostgresPool(os.environ["MOSSWORK_TEST_DATABASE_URL"])
    try:
        _reset_public_schema(db)
        run_migrations(db)
        services = build_shared_services(db=db, config=MossworkConfig(), paths=PathLayout(tmp_path))
        repo = services.execution_repo
        repo.configure_topology({"first": "http://first", "second": "http://second"})
        repo.enable_placements()
        user = services.user_repo.create(username="employee", role="user")
        key = f"invite.default.{user}.assistant"
        services.settings_repo.set(key, "0")
        for node in ("first", "second"):
            repo.register(node, "boot", "worker")
        assert repo.claim_invited_expert("first", "boot") == (user, "assistant")
        assert repo.claim_invited_expert("second", "boot") is None
        services.settings_repo.set(key, "0")
        assert repo.claim_invited_expert("second", "boot") == (user, "assistant")
    finally:
        db.close()
