"""Serialize first boot and verify the existing site before resuming initialization."""

import os
import sys
from pathlib import Path

import psycopg

from octop.config import database_url_from_env, load_config
from octop.infra.db.factory import open_database, require_business_binding
from octop.infra.db.migrate import run_migrations
from octop.infra.db.services import build_shared_services
from octop.infra.execution.roles import initialize, require_initialized
from octop.infra.users.password import hash_password
from octop.infra.utils.paths import PathLayout

paths = PathLayout.from_env()
with psycopg.connect(database_url_from_env(), autocommit=True) as guard:
    if fingerprint := os.environ.get("MOSSWORK_OFFLINE_PG_FINGERPRINT"):
        require_business_binding(guard, fingerprint)
    guard.execute("SELECT pg_advisory_lock(1719071021)")
    if (
        guard.execute("SELECT to_regclass('public.offline_monolith_restore')").fetchone()[0]
        and guard.execute("SELECT 1 FROM offline_monolith_restore WHERE NOT complete").fetchone()
    ):
        raise SystemExit("Complete the pending monolith restore before starting this site")
    site = os.environ["MOSSWORK_OFFLINE_SITE"]
    site_table = guard.execute("SELECT to_regclass('public.offline_site')").fetchone()[0]
    existing = guard.execute("SELECT identity FROM offline_site").fetchone() if site_table else None
    if existing is None and guard.execute("SELECT to_regclass('public.users')").fetchone()[0]:
        raise SystemExit(
            "Unrecognized database; restore the matching site or perform a reviewed migration"
        )
    if existing and existing[0] != site:
        raise SystemExit("Wrong site database")
    if "--check-site" in sys.argv:
        sys.exit(0)
    if existing is None:
        with guard.transaction():
            guard.execute(
                "CREATE TABLE IF NOT EXISTS offline_site (singleton int primary key check(singleton=1), identity text not null)"
            )
            guard.execute("INSERT INTO offline_site VALUES (1,%s)", (site,))
    db = open_database(load_config(paths.config), paths)
    try:
        run_migrations(db)
        if "--migrate-only" not in sys.argv:
            services = build_shared_services(db=db, paths=paths, config=load_config(paths.config))
            if not services.user_repo.get_by_username("admin"):
                services.user_repo.create(
                    username="admin",
                    password_hash=hash_password(os.environ["MOSSWORK_ADMIN_PASSWORD"]),
                    role="admin",
                )
            if (
                services.settings_repo.get("execution.mode") == "distributed-v1"
                and services.settings_repo.get("execution.placement_cutoff") is not None
            ):
                require_initialized(services.db)
            else:
                initialize(Path(os.environ["MOSSWORK_HOME"]))
    finally:
        db.close()
