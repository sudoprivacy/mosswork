"""Stable user shards, runtime activity pins and bounded idle reclamation."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from typing import Any
from urllib.parse import urlsplit

from octop.infra.db.repos.execution import ExecutionConflict

logger = logging.getLogger(__name__)


def worker_topology() -> dict[str, str]:
    if os.environ.get("MOSSWORK_DYNAMIC_WORKERS") == "1":
        return {}
    raw = os.environ.get("MOSSWORK_WORKER_URLS") or '{"runtime-worker":"http://worker:8088"}'
    value = json.loads(raw)
    return validate_topology(value)


def validate_topology(value: Any) -> dict[str, str]:
    if not isinstance(value, dict) or not 1 <= len(value) <= 16:
        raise ValueError("MOSSWORK_WORKER_URLS must map node IDs to fixed HTTP origins")
    for node, origin in value.items():
        if not isinstance(origin, str):
            raise ValueError("MOSSWORK_WORKER_URLS must map node IDs to fixed HTTP origins")
        parsed = urlsplit(origin)
        if (
            not node
            or parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
            or parsed.path not in {"", "/"}
        ):
            raise ValueError("MOSSWORK_WORKER_URLS must map node IDs to fixed HTTP origins")
    normalized = {key: value[key].rstrip("/") for key in sorted(value)}
    if len(set(normalized.values())) != len(value):
        raise ValueError("workers must have distinct origins")
    return normalized


class RuntimeShards:
    def __init__(self, server: Any) -> None:
        self.server = server
        self.service = server.execution
        self.repo = self.service.repo
        self.node, self.incarnation = self.service.node, self.service.incarnation
        self.workers = self.repo.topology()
        if self.node not in self.workers:
            raise ValueError("worker node is absent from the initialized topology")
        if self.service.node_channel is None:
            configured = os.environ.get("MOSSWORK_NODE_CAPACITY", "").strip()
            if configured.isdigit() and int(configured) > 0:
                self.service.capacity = int(configured)
            else:
                from octop.infra.execution.profiles import profile

                self.service.capacity = max(
                    1, (profile().running + len(self.workers) - 1) // len(self.workers)
                )
        self.primary = self.node == self.repo.worker_for(None)
        self.idle_seconds = float(os.environ.get("MOSSWORK_RUNTIME_IDLE_SECONDS", "300"))
        if not 1 <= self.idle_seconds <= 86400:
            raise ValueError("MOSSWORK_RUNTIME_IDLE_SECONDS must be between 1 and 86400")
        self._gate = asyncio.Lock()
        self._pins: Counter[int | None] = Counter()
        self._agent_pins: Counter[str] = Counter()
        self._task: asyncio.Task[None] | None = None
        self._revision = ""
        self._plugins_revision: str | None = None
        self._next_plugin_report = 0.0
        self._site_revision: str | None = None

    def plugins_current(self) -> bool:
        if self.service.node_channel is None:
            return True
        from octop.infra.agents.plugins.site import TARGET

        return bool(
            self._site_revision
            and self.server.services.settings_repo.get(TARGET) == self._site_revision
        )

    def owns_user(self, user: int | None) -> bool:
        return bool(
            not self.service.lease_lost
            and self.plugins_current()
            and self.repo.worker_for(user) == self.node
            and self.repo.node_ready(self.node, self.incarnation)
        )

    def assert_user(self, user: int | None) -> None:
        if not self.plugins_current():
            raise ExecutionConflict("plugin_sync_pending")
        if self.service.lease_lost:
            raise ExecutionConflict("executor_fenced")
        self.repo.own_user(int(user or 0), self.node, self.incarnation)

    def assert_agent(self, user: int | None, agent: str) -> None:
        if not self.plugins_current():
            raise ExecutionConflict("plugin_sync_pending")
        if self.service.lease_lost:
            raise ExecutionConflict("executor_fenced")
        self.repo.own_agent(int(user or 0), self.node, self.incarnation, agent)

    def owns_agent(self, user: int | None, agent: str) -> bool:
        try:
            self.assert_agent(user, agent)
        except ExecutionConflict:
            return False
        return True

    @asynccontextmanager
    async def activity(self, user: int | None, agent: str | None = None) -> AsyncIterator[None]:
        pins: Any = self._agent_pins if agent is not None else self._pins
        key = agent if agent is not None else user
        async with self._gate:
            pins[key] += 1
        try:
            yield
        finally:
            pins[key] -= 1
            if not pins[key]:
                del pins[key]

    async def retry_sandbox[T](
        self, operation: Callable[[], Awaitable[T]], *, timeout: float = 15
    ) -> T:
        """Retry admission after verified idle reclamation, outside registry locks."""
        deadline = time.monotonic() + timeout
        while True:
            try:
                return await operation()
            except ExecutionConflict as exc:
                if str(exc) != "sandbox_memory_exhausted" or time.monotonic() >= deadline:
                    raise
            await self.reap()
            # Give other workers and finishing requests a chance to release RAM.
            await asyncio.sleep(0.1)

    async def start(self) -> None:
        self._revision = await self.service.io.run(self.repo.runtime_revision)
        self._plugins_revision = await self.service.io.run(
            self.server.services.settings_repo.get, "execution.plugins_revision"
        )
        self._task = asyncio.create_task(self._sweep(), name="runtime-idle-reaper")

    async def refresh_configuration(self) -> None:
        registry = self.server.app_runtime.agent_registry
        plugins_revision = await self.service.io.run(
            self.server.services.settings_repo.get, "execution.plugins_revision"
        )
        plugins_changed = plugins_revision != self._plugins_revision
        if self.service.node_channel is not None:
            from octop.infra.agents.plugins.site import TARGET, synchronize

            repo = self.server.services.settings_repo
            target = await self.service.io.run(repo.get, TARGET)
            if not target or target != self._site_revision:
                async with self._gate:
                    if self._pins or self._agent_pins:
                        return
                    try:
                        applied = await self.service.io.run(
                            synchronize,
                            repo,
                            self.server.plugin_manager,
                            self.server.paths.root,
                            target,
                            node=self.node,
                            incarnation=self.incarnation,
                            execution_repo=self.repo,
                        )
                        if applied:
                            await registry.reload_all()
                    except Exception:
                        await self.service.io.run(
                            self.repo.record_plugin_report,
                            self.node,
                            self.incarnation,
                            {"failed": target, "plugins": []},
                        )
                        raise
                    self._site_revision = applied
                    self._next_plugin_report = 0
        if plugins_changed:
            await self.service.io.run(self.server.plugin_manager.load_installed, install_deps=False)
            self._plugins_revision = plugins_revision
        if self.service.node_channel is not None and (
            time.monotonic() >= self._next_plugin_report or plugins_changed
        ):
            from octop.infra.agents.plugins.delivery import node_report

            report = await self.service.io.run(node_report, self.server.plugin_manager)
            report["revision"] = self._site_revision
            await self.service.io.run(
                self.repo.record_plugin_report, self.node, self.incarnation, report
            )
            self._next_plugin_report = time.monotonic() + 60
        revision = await self.service.io.run(self.repo.runtime_revision)
        if revision != self._revision or plugins_changed:
            await registry.on_provider_changed()
            registry.invalidate_mcp_tool_cache()
            if registry.harness_manager is not None:
                registry.harness_manager.set_security_policy(registry.security.harness_policy())
            self._revision = revision

    async def can_reclaim(self) -> bool:
        ready = await self.service.io.run(self.repo.node_ready, self.node, self.incarnation)
        return bool(ready and not self.service.lease_lost)

    async def reap(self) -> list[str]:
        registry = self.server.app_runtime.agent_registry
        removed = []
        failed = None
        pressure = await self.service.io.run(self.repo.sandbox_pressure, self.node)
        for agent, used in sorted(registry.runtime_last_used.items(), key=lambda item: item[1]):
            age = 0 if pressure else self.idle_seconds
            if time.monotonic() - used < age:
                continue
            async with self._gate:
                row = await self.service.io.run(registry.get_row, agent)
                if (
                    row is None
                    or self._pins.get(row.user_id)
                    or self._pins.get(None)
                    or self._agent_pins.get(agent)
                ):
                    continue
                try:
                    if await registry.evict_idle(agent, before=min(used, time.monotonic() - age)):
                        removed.append(agent)
                except ExecutionConflict:
                    raise
                except Exception as exc:
                    # An unconfirmed stop must keep its reservation, but it
                    # must not prevent another eligible runtime being freed.
                    logger.exception("Idle reclamation failed agent=%s", agent)
                    failed = exc
            if pressure:
                pressure = await self.service.io.run(self.repo.sandbox_pressure, self.node)
        if failed is not None and not removed:
            raise failed
        return removed

    async def bootstrap_invited_expert(self) -> None:
        from octop.infra.agents.experts.default_agent import (
            bootstrap_default_agent,
            user_policy_workspace_root,
        )
        from octop.infra.users.expert_access import ExpertAccess

        work = await self.service.io.run(
            self.repo.claim_invited_expert, self.node, self.incarnation
        )
        if work is None:
            return
        user, agent = work
        services = self.server.services
        account = await self.service.io.run(services.user_repo.get, user)
        if (
            account
            and not account.disabled
            and not await self.service.io.run(ExpertAccess(services).assigned_only, user)
        ):
            root = await self.service.io.run(user_policy_workspace_root, self.server, user)
            await bootstrap_default_agent(
                self.server.app_runtime.agent_registry,
                self.server.expert_catalog,
                user_id=user,
                agent_id=agent,
                locale=account.locale,
                root_dir=root,
            )
        await self.service.io.run(services.settings_repo.delete, f"invite.default.{user}.{agent}")

    async def _sweep(self) -> None:
        while True:
            await asyncio.sleep(min(5, self.idle_seconds))
            try:
                # Never mutate a runtime after losing its database fence.
                if not await self.can_reclaim():
                    return
                registry = self.server.app_runtime.agent_registry
                # A configuration reload can also need a new sandbox. Reclaim
                # before retrying it so a budget rejection cannot starve the reaper.
                await self.reap()
                if not await self.can_reclaim():
                    return
                await self.refresh_configuration()
                for agent in tuple(registry._runtime_config_dirty):
                    await registry.reload(agent)
                if self.service.node_channel is not None:
                    await self.bootstrap_invited_expert()
            except Exception:
                logger.exception("runtime refresh/reclamation failed; will retry")

    async def close(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
