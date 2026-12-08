"""Serialize first boot and verify the existing site before resuming initialization."""

import os
import sys
from pathlib import Path

import psycopg
from octop.infra.db.services import build_shared_services
from octop.config import load_config
from octop.infra.db.factory import open_database
from octop.infra.db.migrate import run_migrations
from octop.infra.execution.roles import initialize, require_initialized
from octop.infra.users.password import hash_password
from octop.infra.utils.paths import PathLayout

paths = PathLayout.from_env()
with psycopg.connect(os.environ["MOSSWORK_DATABASE_URL"], autocommit=True) as guard:
    guard.execute("SELECT pg_advisory_lock(1719071021)")
    guard.execute(
        "CREATE TABLE IF NOT EXISTS offline_site (singleton int primary key check(singleton=1), identity text not null)"
    )
    existing = guard.execute("SELECT identity FROM offline_site").fetchone()
    site = os.environ["MOSSWORK_OFFLINE_SITE"]
    if existing is None:
        if guard.execute("SELECT to_regclass('public.users')").fetchone()[0]:
            raise SystemExit(
                "Unrecognized database; restore the matching site or perform a reviewed migration"
            )
        guard.execute("INSERT INTO offline_site VALUES (1,%s)", (site,))
    elif existing[0] != site:
        raise SystemExit("Wrong site database")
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
            if services.settings_repo.get("execution.mode") == "distributed-v1":
                require_initialized(services.db)
            else:
                initialize(Path(os.environ["MOSSWORK_HOME"]))
    finally:
        db.close()
