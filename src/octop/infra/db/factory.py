"""Open a database pool from process configuration."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from octop.config import MossworkConfig, database_env_configured
from octop.infra.db.pool import DatabasePool, PostgresPool, SqlitePool
from octop.infra.utils.paths import PathLayout


def resolve_sqlite_db_path(config: MossworkConfig, paths: PathLayout) -> Path:
    """Return the SQLite file path that ``open_database`` would use for sqlite."""
    db_cfg = config.database
    if config.database_in_file or database_env_configured():
        return db_cfg.resolve_sqlite_path(paths.root)
    return paths.db


def should_defer_control_plane_db(config: MossworkConfig, paths: PathLayout) -> bool:
    """True when first-run setup should delay opening the control-plane DB.

    Defer only for greenfield SQLite installs with no existing DB file and no
    ``MOSSWORK_DATABASE_*`` / PostgreSQL configuration. Password verification and
    early wizard steps then run without a pool.
    """
    if config.database.is_postgresql:
        return False
    if database_env_configured():
        return False
    return not resolve_sqlite_db_path(config, paths).exists()


def require_business_binding(conn: Any, fingerprint: str) -> None:
    """Verify a customer database before running application or maintenance SQL."""
    row = conn.execute(
        "SELECT fingerprint FROM public.mosswork_offline_binding WHERE purpose='business'"
    ).fetchone()
    if not row or row[0] != fingerprint:
        raise ValueError("Business database belongs to another site or purpose")


def open_database(config: MossworkConfig, paths: PathLayout) -> DatabasePool:
    """Return a DB pool for the configured driver.

    When ``config.json`` has no ``database`` section and no ``MOSSWORK_DATABASE_*``
    env overrides are set, falls back to ``paths.db`` (legacy layout).
    """
    db_cfg = config.database
    if db_cfg.is_postgresql:
        pool = PostgresPool(
            db_cfg.postgresql_conninfo(), min_size=db_cfg.pool_min, max_size=db_cfg.pool_max
        )
        if fingerprint := os.environ.get("MOSSWORK_OFFLINE_PG_FINGERPRINT"):
            try:
                with pool.connect() as conn:
                    require_business_binding(conn, fingerprint)
            except Exception:
                pool.close()
                raise
        return pool

    return SqlitePool(resolve_sqlite_db_path(config, paths))
