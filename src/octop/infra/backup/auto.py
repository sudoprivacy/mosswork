"""Automatic system backup scheduling (process-level CronManager job)."""

from __future__ import annotations

import asyncio
import json
import logging
import tempfile
from collections.abc import AsyncIterator, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import asdict, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast

from psycopg import AsyncConnection

from octop.config import BackupConfig, DatabaseConfig, MossworkConfig, load_config
from octop.infra.backup.store import (
    BackupFileInfo,
    is_auto_backup_filename,
    place_backup_file,
    prune_auto_backups,
)
from octop.infra.backup.system_archive import create_system_backup
from octop.infra.cron.trigger import AgentlyMailTrigger, build_trigger
from octop.infra.db.repos.audit import ACTOR_SYSTEM
from octop.infra.errors import ErrorCode, MossworkError

if TYPE_CHECKING:
    from octop.infra.cron.manager import CronManager
    from octop.infra.db.pool import DatabasePool
    from octop.infra.server import MossworkServer
    from octop.infra.utils.paths import PathLayout

logger = logging.getLogger(__name__)

AUTO_BACKUP_JOB_ID = "mosswork_auto_backup"
_AUTO_FILENAME_PREFIX = "mosswork-auto-backup-"
_MANUAL_FILENAME_PREFIX = "mosswork-backup-"

BackupOperation = Literal["create", "restore", "auto", "export"]

_lock = asyncio.Lock()
_active_operation: BackupOperation | None = None

# Shared with manual create so concurrent backups do not overlap.
BACKUP_LOCK = _lock


def get_backup_operation() -> BackupOperation | None:
    """Return the in-flight backup/restore kind, or ``None`` when idle."""
    if not _lock.locked():
        return None
    return _active_operation


def backup_status_payload() -> dict[str, Any]:
    op = get_backup_operation()
    return {"busy": op is not None, "operation": op}


# The same database can be backed up by Control or by the archive-owning Worker.
_BACKUP_ADVISORY_LOCK = 724036


async def site_backup_status(database: DatabaseConfig) -> dict[str, Any]:
    if database.driver != "postgresql":
        return backup_status_payload()
    async with await AsyncConnection.connect(
        database.postgresql_conninfo(), autocommit=True, connect_timeout=5
    ) as conn:
        result = await conn.execute(
            "SELECT a.application_name FROM pg_locks l JOIN pg_stat_activity a ON a.pid=l.pid "
            "WHERE l.locktype='advisory' AND l.granted AND l.classid=0 AND l.objid=%s "
            "AND l.objsubid=1 AND l.database=(SELECT oid FROM pg_database WHERE datname=current_database())",
            (_BACKUP_ADVISORY_LOCK,),
        )
        row = await result.fetchone()
        return {
            "busy": row is not None,
            "operation": row[0].removeprefix("mosswork-backup/") if row else None,
        }


@asynccontextmanager
async def hold_backup_lock(
    operation: BackupOperation, database: DatabaseConfig | None = None
) -> AsyncIterator[None]:
    global _active_operation
    raise_if_backup_busy()
    async with _lock, AsyncExitStack() as stack:
        if database is not None and database.driver == "postgresql":
            conn = await stack.enter_async_context(
                await AsyncConnection.connect(
                    database.postgresql_conninfo(),
                    autocommit=True,
                    connect_timeout=5,
                    application_name=f"mosswork-backup/{operation}",
                )
            )
            result = await conn.execute("SELECT pg_try_advisory_lock(%s)", (_BACKUP_ADVISORY_LOCK,))
            if not (await result.fetchone() or (False,))[0]:
                raise MossworkError.localized(ErrorCode.BACKUP_IN_PROGRESS)
        _active_operation = operation
        try:
            yield
        finally:
            _active_operation = None


async def backup_io[T, **P](func: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
    """A disconnected client must not release the site lock while pg_dump/restore is running."""
    work = asyncio.create_task(asyncio.to_thread(func, *args, **kwargs))
    try:
        return await asyncio.shield(work)
    except asyncio.CancelledError:
        await work
        raise


def raise_if_backup_busy() -> None:
    if _lock.locked():
        raise MossworkError(
            ErrorCode.BACKUP_IN_PROGRESS,
            "a backup or restore is already in progress",
        )


def to_auto_backup_filename(suggested: str) -> str:
    """Map ``mosswork-backup-*.tar.gz`` → ``mosswork-auto-backup-*.tar.gz``."""
    name = Path(suggested).name
    if is_auto_backup_filename(name):
        return name
    if name.startswith(_MANUAL_FILENAME_PREFIX):
        return _AUTO_FILENAME_PREFIX + name.removeprefix(_MANUAL_FILENAME_PREFIX)
    raise MossworkError(ErrorCode.SLASH_BAD_ARGS, f"unexpected backup filename: {name!r}")


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(path)


def persist_backup_config(config_path: Path, backup: BackupConfig) -> MossworkConfig:
    """Merge ``backup`` into ``config.json`` and return the reloaded config."""
    if config_path.exists():
        raw = json.loads(config_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise MossworkError(ErrorCode.INTERNAL_ERROR, "config.json must be a JSON object")
    else:
        raw = {}

    raw["backup"] = {
        "auto_enabled": backup.auto_enabled,
        "schedule": backup.schedule,
        "retention_count": backup.retention_count,
        "include_config": backup.include_config,
        "include_workspaces": backup.include_workspaces,
        "include_skill_packages": backup.include_skill_packages,
        "include_plugins": backup.include_plugins,
        "include_knowledge": backup.include_knowledge,
        "include_chats": backup.include_chats,
    }
    _atomic_write_json(config_path, raw)
    return load_config(config_path)


def backup_config_from_payload(payload: dict[str, Any]) -> BackupConfig:
    """Validate an API/CLI payload into ``BackupConfig``."""
    defaults = BackupConfig()
    schedule = str(payload.get("schedule", defaults.schedule)).strip() or defaults.schedule
    try:
        if isinstance(build_trigger(schedule), AgentlyMailTrigger):
            raise MossworkError(ErrorCode.CRON_TRIGGER_INVALID, "backup requires a time schedule")
    except MossworkError as exc:
        raise MossworkError(
            ErrorCode.SLASH_BAD_ARGS, f"invalid backup schedule: {schedule}"
        ) from exc
    try:
        retention = int(payload.get("retention_count", defaults.retention_count))
    except (TypeError, ValueError) as exc:
        raise MossworkError(ErrorCode.SLASH_BAD_ARGS, "retention_count must be an integer") from exc
    if retention < 1:
        raise MossworkError(ErrorCode.SLASH_BAD_ARGS, "retention_count must be >= 1")
    return BackupConfig(
        auto_enabled=bool(payload.get("auto_enabled", defaults.auto_enabled)),
        schedule=schedule,
        retention_count=retention,
        include_config=bool(payload.get("include_config", defaults.include_config)),
        include_workspaces=bool(payload.get("include_workspaces", defaults.include_workspaces)),
        include_skill_packages=bool(
            payload.get("include_skill_packages", defaults.include_skill_packages)
        ),
        include_plugins=bool(payload.get("include_plugins", defaults.include_plugins)),
        include_knowledge=bool(payload.get("include_knowledge", defaults.include_knowledge)),
        include_chats=bool(payload.get("include_chats", defaults.include_chats)),
    )


def control_backup_config(server: Any) -> BackupConfig:
    """The elected scheduler and all Control API processes read the same plan."""
    raw = server.services.settings_repo.get("control.backup.plan")
    if raw is not None:
        return BackupConfig(**json.loads(raw))
    backup = load_config(server.paths.config).backup
    if backup.auto_enabled:
        return backup
    return replace(
        backup,
        include_workspaces=False,
        include_skill_packages=False,
        include_plugins=False,
        include_knowledge=False,
    )


def require_control_backup_contents(backup: BackupConfig) -> None:
    if any(
        (
            backup.include_workspaces,
            backup.include_skill_packages,
            backup.include_plugins,
            backup.include_knowledge,
        )
    ):
        raise MossworkError.localized(ErrorCode.BACKUP_WORKER_SNAPSHOT_REQUIRED)


def save_control_backup_config(server: Any, backup: BackupConfig) -> None:
    if backup.auto_enabled:
        require_control_backup_contents(backup)
    server.services.settings_repo.set("control.backup.plan", json.dumps(asdict(backup)))


def create_and_store_auto_backup(
    *,
    paths: PathLayout,
    agent_rows: list[Any],
    pool: DatabasePool,
    db_config: DatabaseConfig,
    retention_count: int,
    include_config: bool = True,
    include_workspaces: bool = True,
    include_skill_packages: bool = True,
    include_plugins: bool = True,
    include_knowledge: bool = True,
    include_chats: bool = False,
) -> tuple[BackupFileInfo, list[str]]:
    """Create a selected-content system backup with the auto prefix and prune."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp) / "backup.tar.gz"
        suggested = create_system_backup(
            paths=paths,
            agent_rows=agent_rows,
            pool=pool,
            db_config=db_config,
            dest=tmp_path,
            include_config=include_config,
            include_workspaces=include_workspaces,
            include_skill_packages=include_skill_packages,
            include_plugins=include_plugins,
            include_knowledge=include_knowledge,
            include_chats=include_chats,
        )
        filename = to_auto_backup_filename(suggested)
        entry = place_backup_file(paths, filename, tmp_path)
    deleted = prune_auto_backups(paths, keep=retention_count)
    return entry, deleted


async def run_auto_backup(server: MossworkServer) -> BackupFileInfo | None:
    """Run one automatic backup cycle. Returns ``None`` when skipped (busy/disabled)."""
    if _lock.locked():
        logger.info("auto backup skipped: another backup is already running")
        return None

    if server.services is None:
        logger.warning("auto backup skipped: server services not ready")
        return None
    async with hold_backup_lock("auto", server.services.config.database):
        config = load_config(server.paths.config)

        retention = config.backup.retention_count
        try:
            if server.app_runtime is not None:
                agent_rows = cast(list[Any], server.app_runtime.agent_registry.list_rows())
            else:
                agent_rows = cast(list[Any], server.services.agent_repo.list_all())
            entry, deleted = await backup_io(
                create_and_store_auto_backup,
                paths=server.paths,
                agent_rows=agent_rows,
                pool=server.services.db,
                db_config=server.services.config.database,
                retention_count=retention,
                include_config=config.backup.include_config,
                include_workspaces=config.backup.include_workspaces,
                include_skill_packages=config.backup.include_skill_packages,
                include_plugins=config.backup.include_plugins,
                include_knowledge=config.backup.include_knowledge,
                include_chats=config.backup.include_chats,
            )
        except Exception as exc:
            logger.exception("auto backup failed")
            try:
                server.services.audit_repo.write(
                    actor=ACTOR_SYSTEM,
                    action="backup.auto_failed",
                    target="",
                    payload=str(exc)[:500],
                )
            except Exception:
                logger.exception("failed to write backup.auto_failed audit")
            return None

        try:
            server.services.audit_repo.write(
                actor=ACTOR_SYSTEM,
                action="backup.auto_ok",
                target=entry.name,
                payload=json.dumps({"size": entry.size, "pruned": deleted}),
            )
        except Exception:
            logger.exception("failed to write backup.auto_ok audit")

        logger.info(
            "auto backup wrote %s (%d bytes); pruned %d",
            entry.name,
            entry.size,
            len(deleted),
        )
        return entry


def apply_auto_backup_schedule(cron_manager: CronManager, *, server: MossworkServer) -> None:
    """Register or remove the auto-backup system job from current config."""
    cron_manager.unschedule_system_job(AUTO_BACKUP_JOB_ID)
    config = load_config(server.paths.config)
    if not config.backup.auto_enabled:
        logger.info("auto backup disabled; system job not scheduled")
        return

    schedule = config.backup.schedule
    try:
        build_trigger(schedule)
    except MossworkError:
        logger.warning("auto backup schedule %r is invalid; not scheduling", schedule)
        return

    async def _run() -> None:
        await run_auto_backup(server)

    cron_manager.schedule_system_job(
        AUTO_BACKUP_JOB_ID,
        trigger=schedule,
        func=_run,
    )
    logger.info("auto backup job scheduled (%s)", schedule)


def install_auto_backup_job(cron_manager: CronManager, *, server: MossworkServer) -> None:
    """Boot-time hook: schedule auto backup when enabled in config."""
    apply_auto_backup_schedule(cron_manager, server=server)


def update_server_backup_config(server: MossworkServer, backup: BackupConfig) -> MossworkConfig:
    """Persist backup settings, refresh in-memory config, and reschedule the job."""
    new_config = persist_backup_config(server.paths.config, backup)
    server.config = new_config
    if server.services is not None:
        server.services = replace(server.services, config=new_config)
    if server.app_runtime is not None:
        apply_auto_backup_schedule(server.app_runtime.cron_manager, server=server)
    return new_config
