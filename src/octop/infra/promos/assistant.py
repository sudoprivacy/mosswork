"""Provision the default assistant after a voucher transaction commits."""

from __future__ import annotations

import asyncio
import logging
import time
from contextlib import suppress
from typing import Any

from octop.i18n.domains.agents import NO_MODELS_CONFIGURED
from octop.infra.agents.experts.default_agent import (
    DEFAULT_EXPERT_ID,
    bootstrap_default_agent,
    user_policy_workspace_root,
)
from octop.infra.db.repos.promo_agent_jobs import LEASE_SECONDS, PromoAgentJob, PromoAgentJobRepo
from octop.infra.users.expert_access import ExpertAccess

logger = logging.getLogger(__name__)


class PromoAssistantWorker:
    def __init__(self, server: Any):
        self.server = server
        self._wake = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        self._task = asyncio.create_task(self._run(), name="promo-assistant-jobs")

    def notify(self) -> None:
        self._wake.set()

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    async def _run(self) -> None:
        while True:
            self._wake.clear()
            try:
                if await self.process_one():
                    continue
            except Exception:
                logger.exception("Could not process pending voucher assistants")
            with suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), timeout=5)

    async def process_one(self) -> bool:
        repo = self.server.services.promo_agent_job_repo
        shards = self.server.runtime_shards
        job = await asyncio.to_thread(repo.take, shards.owns_user if shards else None)
        if job is None:
            return False
        started = time.perf_counter()
        try:
            await self._provision_leased(repo, job)
        except asyncio.CancelledError:
            await asyncio.to_thread(repo.finish, job, retry=True)
            raise
        except Exception:
            logger.exception(
                "Voucher assistant failed user_id=%d attempt=%d", job.user_id, job.attempt
            )
            await asyncio.to_thread(repo.finish, job, retry=True)
        else:
            await asyncio.to_thread(repo.finish, job)
            logger.info(
                "Voucher assistant completed user_id=%d attempt=%d elapsed_ms=%.0f",
                job.user_id,
                job.attempt,
                (time.perf_counter() - started) * 1000,
            )
        return True

    async def _provision_leased(self, repo: PromoAgentJobRepo, job: PromoAgentJob) -> None:
        # A slow container may outlive a lease; keep ownership until provisioning finishes.
        work = asyncio.create_task(self._provision(job))
        try:
            while not work.done():
                done, _ = await asyncio.wait({work}, timeout=LEASE_SECONDS / 3)
                if not done and not await asyncio.to_thread(repo.renew, job):
                    raise RuntimeError("Lost voucher assistant job lease")
            await work
        finally:
            work.cancel()
            await asyncio.gather(work, return_exceptions=True)

    async def _provision(self, job: PromoAgentJob) -> None:
        services = self.server.services
        user = await asyncio.to_thread(services.user_repo.get, job.user_id)
        if (
            not user
            or user.disabled
            or await asyncio.to_thread(ExpertAccess(services).assigned_only, job.user_id)
        ):
            return
        registry = self.server.app_runtime.agent_registry
        row = await asyncio.to_thread(services.agent_repo.get, job.agent_id)
        if row is None:
            root_dir = await asyncio.to_thread(user_policy_workspace_root, self.server, job.user_id)
            await bootstrap_default_agent(
                registry,
                self.server.expert_catalog,
                user_id=job.user_id,
                agent_id=job.agent_id,
                root_dir=root_dir,
                defer_bootstrap=False,
            )
        elif row.user_id == job.user_id and row.template_name == DEFAULT_EXPERT_ID:
            if not row.enabled or row.last_state == "stopped":
                return
            await registry.resume_expert_creation(row)
        else:
            raise RuntimeError("Reserved assistant identity does not match its owner and template")
        row = await asyncio.to_thread(services.agent_repo.get, job.agent_id)
        if row and row.last_state == "failed" and row.last_error != NO_MODELS_CONFIGURED:
            raise RuntimeError("Voucher assistant failed to start")
