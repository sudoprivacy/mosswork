"""Serialize first boot and verify the existing site before resuming initialization."""

import json
import os
import sys
import time
from pathlib import Path

import psycopg

from octop.config import database_url_from_env, load_config
from octop.infra.db.factory import open_database, require_business_binding
from octop.infra.db.migrate import run_migrations
from octop.infra.db.services import build_shared_services
from octop.infra.execution.roles import initialize, require_initialized, sync_worker_resources
from octop.infra.users.password import hash_password
from octop.infra.utils.paths import PathLayout


def wait_for_im():
    """A split Communication host can come up before Control has migrated its DB."""
    try:
        versions = json.loads(Path(__file__).with_name("im-migrations.json").read_bytes())
    except (OSError, ValueError):
        raise SystemExit("通信库迁移清单缺失或损坏，请重新核对离线包。") from None
    if (
        not isinstance(versions, list)
        or not versions
        or not all(type(version) is int for version in versions)
        or versions != sorted(set(versions))
    ):
        raise SystemExit("通信库迁移清单无效，请重新核对离线包。")
    url = Path(os.environ["MOSSWORK_IM_DATABASE_URL_FILE"]).read_text().strip()
    expected = os.environ["MOSSWORK_OFFLINE_PG_FINGERPRINT"]
    deadline = time.monotonic() + 180
    actual = "尚未读取迁移记录"
    print("正在检查通信库，请确保 Control 机已执行 sudo ./start.sh。", flush=True)
    try:
        with psycopg.connect(
            url,
            autocommit=True,
            connect_timeout=5,
            options="-c default_transaction_read_only=on -c statement_timeout=5000",
        ) as conn:
            while time.monotonic() < deadline:
                binding, migrations = conn.execute(
                    "SELECT to_regclass('public.mosswork_offline_binding'), "
                    "to_regclass('public.schema_migrations')"
                ).fetchone()
                if binding:
                    rows = conn.execute(
                        "SELECT fingerprint, purpose FROM public.mosswork_offline_binding"
                    ).fetchall()
                    if rows != [(expected, "communication")]:
                        raise SystemExit("通信库归属不匹配，请核对 SITE_ID 和 IM_DB_NAME。")
                    if migrations:
                        rows = conn.execute(
                            "SELECT version FROM public.schema_migrations ORDER BY version"
                        ).fetchall()
                        applied = [row[0] for row in rows]
                        if applied == versions:
                            return
                        actual = str(applied)
                    else:
                        actual = "尚未创建 schema_migrations 表"
                else:
                    actual = "尚未创建通信库绑定表"
                time.sleep(3)
    except psycopg.Error:
        raise SystemExit("通信库检查失败，请核对 IM_DB_* 配置和数据库连接。") from None
    raise SystemExit(
        f"等待通信库迁移超时，期望迁移编号 {versions}，实际为 {actual}。"
        "请核对通信镜像与离线包的迁移版本，在 Control 机完成迁移后再在本机重试 sudo ./start.sh。"
    )


if sys.argv[1:] == ["--wait-im"]:
    wait_for_im()
    sys.exit(0)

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
    action = sys.argv[1] if len(sys.argv) > 1 else None
    worker_action = action in ("--check-worker-stopped", "--add-worker", "--configure-worker")
    if worker_action and (existing is None or len(sys.argv) != 3):
        raise SystemExit("Specify a node on an initialized site")
    if existing is None:
        with guard.transaction():
            guard.execute(
                "CREATE TABLE IF NOT EXISTS offline_site (singleton int primary key check(singleton=1), identity text not null)"
            )
            guard.execute("INSERT INTO offline_site VALUES (1,%s)", (site,))
    db = open_database(load_config(paths.config), paths)
    try:
        if worker_action:
            require_initialized(db)
            services = build_shared_services(db=db, paths=paths, config=load_config(paths.config))
            node = sys.argv[2]
            if action == "--check-worker-stopped":
                services.execution_repo.require_worker_stopped(node)
            else:
                changes = sync_worker_resources(
                    services,
                    add_worker=node if action == "--add-worker" else None,
                    configure_worker=node if action == "--configure-worker" else None,
                )
                print("Worker capacity", changes)
            sys.exit(0)
        run_migrations(db)
        if "--migrate-only" not in sys.argv:
            services = build_shared_services(db=db, paths=paths, config=load_config(paths.config))
            if not services.user_repo.get_by_username("admin"):
                password_file = os.environ.get("MOSSWORK_ADMIN_PASSWORD_FILE")
                services.user_repo.create(
                    username="admin",
                    password_hash=hash_password(
                        Path(password_file).read_text().strip()
                        if password_file
                        else os.environ["MOSSWORK_ADMIN_PASSWORD"]
                    ),
                    role="admin",
                )
            if (
                services.settings_repo.get("execution.mode") == "distributed-v1"
                and services.settings_repo.get("execution.placement_cutoff") is not None
            ):
                require_initialized(services.db)
                print("Worker capacity", sync_worker_resources(services))
            else:
                initialize(Path(os.environ["MOSSWORK_HOME"]))
    finally:
        db.close()
