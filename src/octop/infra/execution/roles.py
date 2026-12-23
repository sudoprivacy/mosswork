"""One-time initialization and the lightweight web process lifecycle."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import time
import uuid
from contextlib import suppress
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from octop.config import load_config
from octop.infra.communication.bridge import CommunicationBridge
from octop.infra.db.factory import open_database
from octop.infra.db.migrate import (
    _current_version,
    _max_discovered_version,
    initialize_checkpoints,
    run_migrations,
)
from octop.infra.db.pool import PostgresPool
from octop.infra.db.services import SharedServices, build_shared_services
from octop.infra.execution.service import ExecutionService
from octop.infra.users.manager import UserManager
from octop.infra.utils.bounded_io import BoundedIO
from octop.infra.utils.paths import PathLayout


def require_resources_migrated(db: Any) -> None:
    """Fence distributed services even when started outside the upgrade driver."""
    if db.dialect != "postgresql":
        return
    with db.connect() as conn:
        has_batch = conn.execute(
            "SELECT to_regclass('public.offline_resource_migration')"
        ).fetchone()[0]
        if (
            has_batch
            and conn.execute(
                "SELECT 1 FROM offline_resource_migration WHERE state <> 'complete' LIMIT 1"
            ).fetchone()
        ):
            raise ValueError("Incomplete resource migration. Resume upgrade.sh --site")
        missing = conn.execute(
            """SELECT 'skill_package', skill_package_id FROM skill_packages p
               WHERE NOT EXISTS (SELECT 1 FROM shared_resource_heads h
                   WHERE h.kind='skill_package' AND h.resource_id=p.skill_package_id)
               UNION ALL
               SELECT 'published_expert', published_expert_id FROM published_experts e
               WHERE NOT EXISTS (SELECT 1 FROM shared_resource_heads h
                   WHERE h.kind='published_expert' AND h.resource_id=e.published_expert_id)
               UNION ALL
               SELECT 'knowledge', document_id FROM knowledge_documents d
               WHERE d.is_dir=0 AND NOT EXISTS (SELECT 1 FROM knowledge_document_sources s
                   WHERE s.document_id=d.document_id) LIMIT 1"""
        ).fetchone()
        if missing:
            raise ValueError(f"Unmigrated {missing[0]} {missing[1]}. Run upgrade.sh --site")


def require_initialized(db: Any) -> None:
    if db.dialect != "postgresql":
        raise ValueError("web/worker roles require PostgreSQL")
    if _current_version(db) != _max_discovered_version(db.dialect):
        raise ValueError("run mosswork run --role init with this build before starting web/worker")
    from octop.infra.db.services import RepoBundle

    repos = RepoBundle.from_pool(db)
    if (
        repos.execution_repo.mode() != "distributed-v1"
        or repos.settings_repo.get("execution.checkpoints_initialized") != "1"
        or repos.settings_repo.get("execution.sandbox_budget_initialized") != "1"
    ):
        raise ValueError("distributed execution has not been initialized")


def _revoked_workers() -> frozenset[str]:
    revoked = json.loads(os.environ.get("MOSSWORK_REVOKED_WORKERS", "[]"))
    if not isinstance(revoked, list) or not all(isinstance(node, str) for node in revoked):
        raise ValueError("MOSSWORK_REVOKED_WORKERS must list revoked worker IDs")
    return frozenset(revoked)


def sync_worker_resources(
    services: SharedServices, *, add_worker: str | None = None, configure_worker: str | None = None
) -> dict[str, int]:
    """Read this invocation's verified install material, never the running Control's env."""
    from octop.infra.execution.profiles import memory_bytes, worker_resources
    from octop.infra.execution.shards import worker_topology

    if os.environ.get("MOSSWORK_DYNAMIC_WORKERS") == "1":
        if add_worker or configure_worker:
            raise ValueError("dynamic_worker_enrollment_required")
        services.execution_repo.initialize_dynamic_workers(os.environ["MOSSWORK_OFFLINE_SITE"])
        return {}
    resources = worker_resources(os.environ["MOSSWORK_WORKER_RESOURCES"])
    total = os.environ.get("MOSSWORK_SANDBOX_TOTAL_MEMORY")
    return services.execution_repo.sync_worker_resources(
        worker_topology(),
        {node: asdict(item) for node, item in resources.items()},
        revoked=_revoked_workers(),
        add_worker=add_worker,
        configure_worker=configure_worker,
        memory_limit=memory_bytes(total) if total else None,
    )


def initialize(home: Path) -> None:
    paths = PathLayout(home)
    paths.ensure_root()
    config = load_config(paths.config)
    if not config.database.is_postgresql:
        raise ValueError("role initialization requires PostgreSQL")
    db = open_database(config, paths)
    try:
        services = build_shared_services(db=db, paths=paths, config=config)
        if _current_version(db) >= 29 and any(
            node["role"] == "worker" and node["state"] != "stopped"
            for node in services.execution_repo.nodes()
        ):
            raise ValueError(
                "stop the existing worker and record its stop proof before initialization"
            )
        run_migrations(db)
        assert isinstance(db, PostgresPool)
        from octop.infra.market.packaged_skills import seed_startup_market

        seed_startup_market(services)
        initialize_checkpoints(db, config.database.postgresql_conninfo())
        # Never change an existing secret or any provider credentials.
        if services.secret_repo.get("jwt") is None:
            services.secret_repo.get_or_create("jwt", lambda: secrets.token_bytes(32))
        from octop.infra.agents.plugins.manager import PluginManager

        plugins = PluginManager(plugins_dir=paths.plugins_dir, config_path=paths.config)
        plugins.seed_bundled()
        plugins.load_installed(install_deps=True)
        from octop.infra.execution.profiles import (
            memory_bytes,
            model_concurrency,
            profile,
            resource_profile,
            worker_resources,
        )

        dynamic = os.environ.get("MOSSWORK_DYNAMIC_WORKERS") == "1"
        raw_resources = "" if dynamic else os.environ.get("MOSSWORK_WORKER_RESOURCES", "").strip()
        resources = worker_resources(raw_resources) if raw_resources else {}
        limits = resource_profile(resources) if resources else profile()
        from octop.infra.execution.shards import worker_topology

        topology = worker_topology()
        revoked = _revoked_workers()
        if resources and (
            resources.keys() & revoked or resources.keys() | revoked != topology.keys()
        ):
            raise ValueError("worker resource definitions must match worker topology")
        if dynamic:
            services.execution_repo.initialize_dynamic_workers(os.environ["MOSSWORK_OFFLINE_SITE"])
        else:
            services.execution_repo.configure_topology(topology)
        if dynamic or os.environ.get("MOSSWORK_CONTROL_URL"):
            services.execution_repo.enable_placements()
        if (not resources and not dynamic) or services.execution_repo.mode() != "distributed-v1":
            services.execution_repo.configure(
                running=limits.running,
                models=model_concurrency(),
                queued=limits.queued,
                user_queued=8,
            )
        if resources:
            sync_worker_resources(services)
        elif not dynamic:
            services.execution_repo.configure_sandbox_budget(
                total=memory_bytes(
                    os.environ.get(
                        "MOSSWORK_SANDBOX_TOTAL_MEMORY", str(limits.sandbox_total_memory)
                    )
                ),
                sandbox=memory_bytes(
                    os.environ.get("MOSSWORK_SANDBOX_MEMORY", str(limits.sandbox_memory))
                ),
            )
        services.settings_repo.set("execution.mode", "distributed-v1")
        services.settings_repo.set("execution.checkpoints_initialized", "1")
        services.settings_repo.set("execution.sandbox_budget_initialized", "1")
    finally:
        db.close()


class ManagementProcess:
    def __init__(self, home: Path) -> None:
        self.paths = PathLayout(home)
        self.config = load_config(self.paths.config)
        self.services = build_shared_services(
            db=open_database(self.config, self.paths), paths=self.paths, config=self.config
        )
        try:
            require_initialized(self.services.db)
            require_resources_migrated(self.services.db)
            if self.services.secret_repo.get("jwt") is None:
                raise ValueError("JWT secret missing; run the one-time init role")
        except BaseException:
            self.services.db.close()
            raise
        self.management_io = BoundedIO(workers=2, capacity=24)
        self.user_manager = UserManager(self.services)
        self.communication = CommunicationBridge(self.services)
        self.app_runtime = SimpleNamespace(user_manager=self.user_manager)
        self._started = False
        self._started_at = int(time.time())

    @property
    def database_bound(self) -> bool:
        return self._started


class ControlProcess(ManagementProcess):
    role = "control"

    def __init__(self, home: Path) -> None:
        from octop.infra.agents.experts.catalog import ExpertCatalog, default_library_root
        from octop.infra.auth.ldap.service import LdapAuthService
        from octop.infra.auth.ldap.throttle import LdapBindThrottle
        from octop.infra.auth.sso.service import SsoService
        from octop.infra.users.employee_resources import EmployeeResources
        from octop.infra.users.source_publication import SourcePublication

        super().__init__(home)
        self.expert_catalog = ExpertCatalog(
            default_library_root(), extra_roots=[self.paths.expert_market_dir]
        )
        self.expert_catalog.refresh()
        self.ldap_service = LdapAuthService(self.services, self.user_manager)
        self.ldap_bind_throttle = LdapBindThrottle(
            max_attempts=self.config.login_max_attempts,
            window_seconds=60,
            block_seconds=self.config.login_lockout_seconds,
        )
        self.sso_service = SsoService(self.services, self.user_manager)
        self.employee_resources = EmployeeResources(self)
        self.employee_resources.publication = SourcePublication(
            self.employee_resources, shared=True
        )
        self._sweeper: asyncio.Task[None] | None = None
        self._scheduler: asyncio.Task[None] | None = None

    async def _expire_leases(self) -> None:
        while True:
            try:
                await self.management_io.run(self.services.execution_repo.expire_nodes)
            except Exception:
                logging.getLogger(__name__).exception("Control lease sweep failed")
            await asyncio.sleep(5)

    async def start(self) -> None:
        from octop.infra.cron.control import ControlScheduler
        from octop.infra.market.packaged_skills import seed_startup_market

        if self._started:
            return
        if (
            await self.management_io.run(
                self.services.settings_repo.get, "execution.placement_cutoff"
            )
            is None
        ):
            raise ValueError("Control requires initialized instance placements")
        await self.management_io.run(seed_startup_market, self.services)
        await self.communication.start(background=False)
        self._sweeper = asyncio.create_task(self._expire_leases(), name="control-lease-sweep")
        self._scheduler = asyncio.create_task(
            ControlScheduler(self).serve(), name="control-scheduler"
        )
        self._started = True

    async def stop(self) -> None:
        self._started = False
        for task in (self._scheduler, self._sweeper):
            if task is not None:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
        await self.employee_resources.drain()
        await self.communication.stop()
        await self.management_io.drain()
        self.services.db.close()


class WebProcess(ManagementProcess):
    role = "web"

    def __init__(self, home: Path, *, node: str, incarnation: str | None = None) -> None:
        super().__init__(home)
        self.execution = ExecutionService(
            self.services.execution_repo,
            node=node,
            incarnation=incarnation or uuid.uuid4().hex,
            role="web",
            conninfo=self.config.database.postgresql_conninfo(),
        )

    async def start(self) -> None:
        logging.basicConfig(level=logging.INFO)
        await self.execution.start()
        await self.communication.start(background=False)
        self._started = True

    async def stop(self) -> None:
        await self.communication.stop()
        await self.execution.close()
        await self.management_io.drain()
        self.services.db.close()
        self._started = False
