"""Distributed scheduling on Control. Runtime effects belong to the claimed execution."""

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from dataclasses import asdict, replace
from datetime import UTC, datetime
from typing import Any

from psycopg import AsyncConnection

from octop.infra.backup.auto import (
    AUTO_BACKUP_JOB_ID,
    backup_io,
    control_backup_config,
    create_and_store_auto_backup,
    hold_backup_lock,
    require_control_backup_contents,
)
from octop.infra.backup.store import BackupFileInfo
from octop.infra.communication.bridge import CommunicationBridge
from octop.infra.cron.delivery import CronDeliveryCommand
from octop.infra.cron.manager import CronManager
from octop.infra.db.repos.execution import TERMINAL, ExecutionConflict
from octop.infra.proactive.scheduler import ProactiveCareScheduler
from octop.infra.setup.tls.renewal import install_auto_renewal_job

logger = logging.getLogger(__name__)


class ControlDelivery:
    def __init__(self, server: Any, check_leader: Callable[[], Awaitable[None]]) -> None:
        self.server = server
        self.check_leader = check_leader

    async def _submit(
        self,
        schedule: str,
        at: str,
        agent: str,
        session_key: str,
        user: int,
        request: dict[str, Any],
        *,
        fresh: bool = False,
    ) -> dict[str, Any]:
        read = self.server.management_io.run
        services = self.server.services
        repo = services.execution_repo
        await self.check_leader()
        previous = await read(repo.scheduled, schedule, at)
        if previous is not None:
            if previous["agent_id"] != agent or previous["user_id"] != user:
                raise ExecutionConflict("execution_identity_conflict")
            return dict(previous)
        await self.server.employee_resources.authorize(user, agent)
        session = await read(services.session_repo.get, session_key)
        if session is None or (session.agent_id, session.user_id) != (agent, user):
            raise ExecutionConflict("thread_not_owned")
        identity = hashlib.sha256(f"{schedule}\0{at}".encode()).hexdigest()
        thread = session.thread_id
        if fresh:
            thread = "cron-" + identity
            if await read(services.thread_repo.get, thread) is None:
                await read(
                    services.thread_repo.insert,
                    thread_id=thread,
                    agent_id=agent,
                    user_id=user,
                    channel_type=session.channel_type,
                    session_key=session_key,
                    last_active=0,
                )
        await self.check_leader()
        return dict(
            await read(
                repo.submit,
                user=user,
                agent=agent,
                thread=thread,
                operation="cron",
                key=identity,
                request=request,
                schedule=(schedule, at),
            )
        )

    async def deliver(self, command: CronDeliveryCommand) -> None:
        if command.scheduled_at is None:
            raise ValueError("scheduled fire time missing")
        run = await self._submit(
            command.cron_id,
            command.scheduled_at,
            command.agent_id,
            command.session_key,
            command.user_id,
            {"mode": "control_cron", "command": asdict(command)},
            fresh=command.fresh_thread,
        )
        while run["state"] not in TERMINAL | {"unknown"}:
            await asyncio.sleep(2)
            run = await self.server.management_io.run(
                self.server.services.execution_repo.get, run["run_id"]
            )
        if run["state"] != "completed":
            raise ExecutionConflict("cron_execution_incomplete")

    async def run(self, agent: str, session_key: str) -> None:
        row = await self.server.management_io.run(self.server.services.agent_repo.get, agent)
        if row is None or not row.enabled or row.user_id is None:
            return
        at = datetime.now(UTC).replace(second=0, microsecond=0).isoformat()
        await self._submit(
            "proactive:" + agent,
            at,
            agent,
            session_key,
            row.user_id,
            {"mode": "proactive", "session_key": session_key},
        )


class ControlScheduler:
    def __init__(self, server: Any) -> None:
        self.server = server

    async def serve(self) -> None:
        while True:
            try:
                async with await AsyncConnection.connect(
                    self.server.config.database.postgresql_conninfo(),
                    autocommit=True,
                    connect_timeout=5,
                ) as conn:
                    result = await conn.execute("SELECT pg_try_advisory_lock(724035)")
                    if (await result.fetchone() or (False,))[0]:

                        async def check_leader() -> None:
                            await conn.execute("SELECT 1")

                        async def reserve(job: str, at: str) -> bool:
                            stamp = str(int(datetime.fromisoformat(at).timestamp()))
                            write = await conn.execute(
                                "INSERT INTO settings(key,value) VALUES(%s,%s) ON CONFLICT(key) "
                                "DO UPDATE SET value=excluded.value WHERE CAST(settings.value AS BIGINT) "
                                "< CAST(excluded.value AS BIGINT) RETURNING value",
                                ("control.last_fire." + job, stamp),
                            )
                            return await write.fetchone() is not None

                        async def report_backup(schedule: str) -> None:
                            await conn.execute(
                                "INSERT INTO settings(key,value) VALUES('control.backup.scheduled',%s) "
                                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                                (f"{conn.info.backend_pid}:{schedule}",),
                            )

                        await self._lead(check_leader, reserve, report_backup)
            except Exception:
                logger.exception("Control scheduling interrupted")
            await asyncio.sleep(2)

    async def backup(self, *, scheduled: bool = False) -> BackupFileInfo | None:
        server = self.server
        backup = await server.management_io.run(control_backup_config, server)
        if scheduled and not backup.auto_enabled:
            return None
        audit = server.services.audit_repo.system_event
        async with hold_backup_lock("auto", server.config.database):
            try:
                require_control_backup_contents(backup)
                rows = await server.management_io.run(server.services.agent_repo.list_all)
                entry, _ = await backup_io(
                    create_and_store_auto_backup,
                    paths=server.paths,
                    agent_rows=rows,
                    pool=server.services.db,
                    db_config=server.config.database,
                    retention_count=backup.retention_count,
                    include_config=backup.include_config,
                    include_chats=backup.include_chats,
                    include_workspaces=False,
                    include_skill_packages=False,
                    include_plugins=False,
                    include_knowledge=False,
                )
            except Exception as exc:
                await server.management_io.run(audit, "backup.auto_failed", payload=str(exc)[:500])
                raise
            await server.management_io.run(audit, "backup.auto_ok", target=entry.name)
            return entry

    async def _lead(
        self,
        check_leader: Callable[[], Awaitable[None]],
        reserve: Callable[[str, str], Awaitable[bool]],
        report_backup: Callable[[str], Awaitable[None]],
    ) -> None:
        await report_backup("")
        server = self.server
        repos = server.services.repos
        delivery: Any = ControlDelivery(server, check_leader)
        cron = CronManager(
            gateway=server.app_runtime,
            delivery_service=delivery,
            repos=repos,
            timezone=server.config.default_timezone,
            reserve_system_fire=reserve,
        )
        care = ProactiveCareScheduler(
            care_service=delivery,
            config_repo=repos.proactive_care_config_repo,
            session_repo=repos.session_repo,
            agent_repo=repos.agent_repo,
            user_repo=repos.user_repo,
            default_timezone=server.config.default_timezone,
        )
        bridge = CommunicationBridge(server.services)
        previous_jobs: dict[str, Any] = {}
        previous_care: dict[str, Any] = {}
        async with AsyncExitStack() as cleanup:
            cleanup.push_async_callback(bridge.stop)
            await bridge.start(background=True)
            cleanup.push_async_callback(cron.shutdown)
            cleanup.push_async_callback(care.shutdown)
            await cron.boot(paused=True)
            cron._scheduler.resume()
            install_auto_renewal_job(cron, paths=server.paths)

            async def fire_backup() -> None:
                await self.backup(scheduled=True)

            previous_backup = None
            reported_schedule = ""
            while True:
                await check_leader()
                backup = await server.management_io.run(control_backup_config, server)
                if backup != previous_backup:
                    cron.unschedule_system_job(AUTO_BACKUP_JOB_ID)
                    if backup.auto_enabled:
                        cron.schedule_system_job(
                            AUTO_BACKUP_JOB_ID, trigger=backup.schedule, func=fire_backup
                        )
                    previous_backup = backup
                scheduled = backup.schedule if cron.has_system_job(AUTO_BACKUP_JOB_ID) else ""
                if scheduled != reported_schedule:
                    await report_backup(scheduled)
                    reported_schedule = scheduled
                rows = await server.management_io.run(
                    repos.cron_repo.list_all, include_disabled=False
                )
                jobs = {
                    row.cron_id: replace(
                        row, last_status=None, last_error=None, last_run_at=None, updated_at=0
                    )
                    for row in rows
                }
                for key in previous_jobs.keys() - jobs.keys():
                    await cron._unschedule(key)
                for key, job in jobs.items():
                    if previous_jobs.get(key) != job:
                        await cron._unschedule(key)
                        await cron.register_control_job(job)
                previous_jobs = jobs
                configs = {
                    cfg.agent_id: cfg
                    for cfg in await server.management_io.run(
                        repos.proactive_care_config_repo.list_enabled
                    )
                }
                for key in previous_care.keys() - configs.keys():
                    care.cancel(key)
                for key, cfg in configs.items():
                    if previous_care.get(key) != cfg:
                        care.reschedule(key)
                previous_care = configs
                await asyncio.sleep(2)
