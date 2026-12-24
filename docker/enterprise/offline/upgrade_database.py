"""Read-only offline upgrade checks and a restorable Control database snapshot."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import tempfile
import time
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psycopg
import site_backup as backup
from check_customer_pg import inspect
from upgrade_sync import legacy_external_pg

from octop.infra.db.migrate import _max_discovered_version

# The sync table is the batch-specific restore point for --finish-rollback.
EXCLUDE = "--exclude-table=public.moss_offline_upgrade_reports"


def tool_version(tool: str) -> int:
    output = subprocess.check_output([tool, "--version"], text=True)
    match = re.search(r"\b(\d+)\.", output)
    if not match:
        raise ValueError(f"cannot determine {tool} version")
    return int(match[1])


def schema_version(conn: Any) -> int:
    row = conn.execute("SELECT version FROM _schema_version").fetchone()
    version = int(row[0]) if row else 0
    target = _max_discovered_version("postgresql")
    if not 48 <= version <= target:
        raise ValueError(f"unsupported schema {version}, expected 48..{target}")
    return version


def site_volumes(site: str, *, stopped: bool = False) -> list[str]:
    with psycopg.connect(backup.database_url("app"), connect_timeout=5) as conn:
        conn.read_only = True
        if conn.execute("SELECT identity FROM offline_site").fetchall() != [(site,)]:
            raise ValueError("wrong site database")
        schema_version(conn)
        unknown = conn.execute(
            "SELECT run_id FROM execution_runs WHERE state='unknown' ORDER BY run_id"
        ).fetchall()
        if unknown:
            raise ValueError(
                "resolve unknown runs before upgrade: " + ", ".join(r[0] for r in unknown)
            )
        if (
            stopped
            and conn.execute(
                "SELECT 1 FROM execution_runs WHERE state IN "
                "('running','cancel_requested','awaiting_approval') LIMIT 1"
            ).fetchone()
        ):
            raise ValueError("resolve active runs before backup")
        row = conn.execute("SELECT value FROM settings WHERE key='execution.workers'").fetchone()
        topology = json.loads(row[0]) if row else {}
        configured = os.getenv("MOSSWORK_WORKER_URLS")
        if (
            not row
            or (not topology and os.getenv("MOSSWORK_DYNAMIC_WORKERS") != "1")
            or (configured and json.loads(configured) != topology)
        ):
            raise ValueError("missing or changed Worker topology")
        rows = conn.execute(
            "SELECT node_id, volume_name, agent_id FROM execution_placements ORDER BY node_id,agent_id"
        ).fetchall()
    lines = []
    for node, volume, agent in rows:
        if node not in topology:
            raise ValueError(f"unknown placement owner: {node}")
        if volume is None:
            continue
        if not all(
            re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", key) for key in (node, volume, agent)
        ):
            raise ValueError("invalid workspace volume, Worker or agent ID")
        lines.append("\t".join((node, volume, agent)))
    return lines


def external_pg() -> bool:
    if site := os.getenv("MOSSWORK_LOCAL_SITE"):
        from check_customer_pg import managed_instance

        with (
            psycopg.connect(backup.database_url("app"), connect_timeout=5) as app,
            psycopg.connect(backup.database_url("im"), connect_timeout=5) as im,
        ):
            instance = managed_instance(app, site, "business")
            if managed_instance(im, site, "communication") != instance:
                raise ValueError("两库归属或内置 PostgreSQL 实例不一致")
            return instance is None
    if os.getenv("MOSSWORK_OFFLINE_PG_FINGERPRINT"):
        return True
    with (
        psycopg.connect(backup.database_url("app"), connect_timeout=5) as app,
        psycopg.connect(backup.database_url("im"), connect_timeout=5) as im,
    ):
        return legacy_external_pg(app, im)


def preflight() -> int:
    fingerprint = os.getenv("MOSSWORK_OFFLINE_PG_FINGERPRINT")
    external = external_pg()
    database_bytes = 0
    dump = None if external else tool_version("pg_dump")
    if dump is not None and tool_version("pg_restore") < dump:
        raise ValueError("pg_restore must be at least as new as pg_dump")
    for db, purpose in (("app", "business"), ("im", "communication")):
        with psycopg.connect(backup.database_url(db), connect_timeout=5) as conn:
            if fingerprint:
                # Inspect migration rights on the writable primary without changing any data.
                inspect(conn, purpose, fingerprint, bound=True)  # type: ignore[no-untyped-call]
            else:
                conn.read_only = True
            if dump is not None and conn.info.server_version // 10000 > dump:
                raise ValueError(f"{db}: pg_dump {dump} is older than PostgreSQL server")
            if (
                db == "im"
                and not conn.execute(
                    "SELECT to_regclass('public.messages') IS NOT NULL "
                    "AND to_regclass('public.schema_migrations') IS NOT NULL"
                ).fetchall()[0][0]
            ):
                raise ValueError("wrong or uninitialized communication database")
            if external:
                continue
            database_bytes += conn.execute(
                "SELECT pg_database_size(current_database())"
            ).fetchone()[0]
            if conn.execute(
                """SELECT EXISTS (SELECT FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
                   WHERE n.nspname NOT LIKE 'pg_%' AND n.nspname <> 'information_schema'
                   AND c.relkind IN ('r','p','S','m') AND NOT has_table_privilege(c.oid,'SELECT'))"""
            ).fetchall()[0][0]:
                raise ValueError(f"{db}: missing PostgreSQL backup privileges")
        subprocess.run(
            ["pg_dump", "-w", EXCLUDE, "--schema-only", "--lock-wait-timeout=5s", "-f", os.devnull],
            env=backup.pg_env(db),
            check=True,
        )
    if not external and any(db["stats"] != "on" for db in backup.checkpoint(upgrade=True).values()):
        raise ValueError("PostgreSQL track_counts must be enabled")
    return (database_bytes + 1023) // 1024


def export_source_objects(stage: Path, plan: dict[str, Any]) -> None:
    # Versions 48 and 49 have publication heads but neither shared resource table.
    from octop.infra.backup.source_store import _export
    from octop.infra.db.pool import PostgresPool
    from octop.infra.db.repos.source_objects import SourceObjectRepo
    from octop.infra.users.source_publication_objects import SourceObjects

    root = stage / "source-objects"
    with closing(PostgresPool(backup.database_url("app"))) as pool:
        with pool.connect() as conn:
            heads = conn.execute(
                "SELECT manifest_sha256 FROM resource_source_heads WHERE manifest_sha256 IS NOT NULL "
                "UNION SELECT digest FROM source_node_shards"
            ).fetchall()
            manifests = []
            if plan["schema"] >= 50:
                manifests.extend(
                    conn.execute("SELECT manifest FROM shared_resource_versions").fetchall()
                )
            if plan["schema"] >= 51:
                manifests.extend(
                    conn.execute(
                        "SELECT json_build_array(manifest_json::json)::text FROM knowledge_document_sources"
                    ).fetchall()
                )
        _export(root, heads, manifests, SourceObjects(root, SourceObjectRepo(pool)))
    if plan["s3"]:
        backup.pack(root, stage / "source-objects.tar.gz")


def external_objects(site: str, batch: str, output: Path) -> None:
    """Customer databases stay with the DBA. Only referenced S3 objects are collected."""
    site_volumes(site, stopped=True)
    print("External PostgreSQL: database dump skipped for both databases")
    if not os.environ.get("MOSSWORK_SOURCE_S3_BUCKET"):
        return
    with psycopg.connect(backup.database_url("app"), connect_timeout=5) as conn:
        conn.read_only = True
        schema = schema_version(conn)
    destination = output / "objects"
    identity = {
        "format": 1,
        "scope": "upgrade-source-objects",
        "site": site,
        "batch": batch,
        "schema": schema,
        "s3": True,
        "database_backup": False,
        "bucket": os.environ["MOSSWORK_SOURCE_S3_BUCKET"],
    }
    name = "source-objects.tar.gz"
    if destination.exists():
        record = destination / "plan.json"
        archive = destination / name
        receipt = destination / f"{name}.json"
        if destination.is_symlink() or any(
            path.is_symlink() or not path.is_file() for path in (record, archive, receipt)
        ):
            raise ValueError("invalid object backup directory")
        plan = json.loads(record.read_bytes())
        if any(plan.get(k) != v for k, v in identity.items()):
            raise ValueError("wrong site or object backup batch")
        if json.loads(receipt.read_bytes()) != backup.receipt(plan, archive):
            raise ValueError("invalid source-objects.tar.gz checksum")
        return
    plan = {**identity, "created": datetime.now(UTC).isoformat()}
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output) as tmp:
        stage = Path(tmp) / "objects"
        stage.mkdir()
        export_source_objects(Path(tmp), plan)
        (Path(tmp) / name).rename(stage / name)
        backup.write_json(stage / "plan.json", plan)
        backup.write_json(stage / f"{name}.json", backup.receipt(plan, stage / name))
        stage.rename(destination)


def wait_for_dba(batch: str, output: Path) -> None:
    confirmation = output / "dba-confirmed"
    print(
        f"所有主机已停写。请 DBA 现在备份两个库（含 public.moss_offline_upgrade_sync）。"
        f"备份核验后，在 Control 站点目录执行 sudo touch upgrade-backups/{batch}/dba-confirmed",
        flush=True,
    )
    deadline = time.monotonic() + 3600
    while not confirmation.is_file() or confirmation.is_symlink():
        if time.monotonic() >= deadline:
            raise ValueError("等待 DBA 确认超时，请核实备份后使用原批次续跑")
        time.sleep(2)


def snapshot(site: str, batch: str, output: Path, *, coordinated: bool = False) -> None:
    if external_pg():
        external_objects(site, batch, output)
        if coordinated:
            wait_for_dba(batch, output)
        return
    destination = output / "databases"
    identity = {"format": 1, "scope": "upgrade-databases", "site": site, "batch": batch}
    if destination.exists():
        record = destination / "plan.json"
        if destination.is_symlink() or record.is_symlink() or not record.is_file():
            raise ValueError("invalid database backup directory")
        plan = json.loads(record.read_bytes())
        if any(plan.get(k) != v for k, v in identity.items()):
            raise ValueError("wrong site or backup batch")
        backup.verify(plan, destination)
        return
    before = backup.checkpoint(upgrade=True)
    plan = {
        **identity,
        "created": datetime.now(UTC).isoformat(),
        "databases": before,
        **backup.inventory(site),
    }
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output) as tmp:
        stage = Path(tmp) / "databases"
        stage.mkdir()
        backup.write_json(stage / "plan.json", plan)
        for db in backup.DATABASES:
            path = stage / f"{db}.dump"
            subprocess.run(
                ["pg_dump", "-w", EXCLUDE, "-Fc", "-f", path],
                env=backup.pg_env(db),
                check=True,
            )
            # Read every compressed block. --list only validates the table of contents.
            subprocess.run(["pg_restore", "-f", os.devnull, path], check=True)
        export_source_objects(Path(tmp), plan)
        if plan["s3"]:
            (Path(tmp) / "source-objects.tar.gz").rename(stage / "source-objects.tar.gz")
        for name in backup.components(plan):
            backup.write_json(stage / f"{name}.json", backup.receipt(plan, stage / name))
        backup.verify(plan, stage)
        if before != backup.checkpoint(upgrade=True):
            raise ValueError("database changed during backup, stop writers and retry")
        stage.rename(destination)


def main() -> None:
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("preflight", "volumes", "backup"))
    parser.add_argument("--site", required=True)
    parser.add_argument("--batch", required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--coordinated", action="store_true")
    args = parser.parse_args()
    if not args.site or not args.batch:
        parser.error("missing upgrade site or batch")
    volumes = site_volumes(args.site)
    if args.command == "volumes":
        for line in volumes:
            print(line)
        return
    database_kib = preflight()
    if args.command == "preflight":
        print(database_kib)
        return
    if args.command == "backup":
        snapshot(args.site, args.batch, args.output, coordinated=args.coordinated)


if __name__ == "__main__":
    try:
        main()
    except psycopg.Error as exc:
        raise SystemExit(
            f"Database connection or schema check failed ({type(exc).__name__})"
        ) from None
    except (OSError, subprocess.CalledProcessError, ValueError) as exc:
        raise SystemExit(str(exc)) from None
