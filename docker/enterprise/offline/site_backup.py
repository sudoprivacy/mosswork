"""Collect a stopped site's data on each host. See site_backup.md for the runbook."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import tarfile
import tempfile
import uuid
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, unquote, urlsplit

DATABASES = {"app": "MOSSWORK_DATABASE_URL", "im": "MOSSWORK_IM_DATABASE_URL"}
ROLES = ("control", "web", "edge", "communication")


def database_url(database: str) -> str:
    name = DATABASES[database]
    path = os.getenv(name + "_FILE")
    value = Path(path).read_text().strip() if path else os.environ.get(name, "")
    if not value.startswith(("postgres://", "postgresql://")):
        raise ValueError(f"missing PostgreSQL URL in {name}")
    return value


def pg_env(database: str) -> dict[str, str]:
    name = DATABASES[database]
    url = urlsplit(database_url(database))
    if url.scheme not in ("postgresql", "postgres") or not url.path.strip("/"):
        raise ValueError(f"missing PostgreSQL URL in {name}")
    env = os.environ.copy()
    for key in DATABASES.values():
        env.pop(key, None)
        env.pop(key + "_FILE", None)
    for key, value in {
        "PGUSER": url.username,
        "PGPASSWORD": url.password,
        "PGHOST": url.hostname,
        "PGPORT": str(url.port or 5432),
        "PGDATABASE": url.path[1:],
    }.items():
        if value is not None:
            env[key] = unquote(value)
    for option, value in parse_qsl(url.query):
        if option not in ("sslmode", "sslrootcert", "sslcert", "sslkey", "connect_timeout", "host"):
            raise ValueError(f"unsupported PostgreSQL URL option: {option}")
        env["PG" + option.upper()] = value
    return env


def query(database: str, sql: str) -> Any:
    result = subprocess.check_output(
        ["psql", "-X", "-w", "-qAt", "-v", "ON_ERROR_STOP=1", "-c", sql],
        env=pg_env(database),
    )
    return json.loads(result)


def check_source_objects() -> None:
    if query(
        "app",
        """SELECT count(*) FROM source_objects
                       WHERE encode(sha256(content), 'hex') <> sha256""",
    ):
        raise ValueError("corrupt source object in database")
    if query(
        "app",
        """WITH files AS (
          SELECT f.value AS file FROM shared_resource_versions v
          CROSS JOIN LATERAL jsonb_each(v.manifest::jsonb) f
          UNION ALL SELECT manifest_json::jsonb FROM knowledge_document_sources
        ), required AS (
          SELECT jsonb_array_elements_text(file->'chunks') AS digest FROM files
          UNION SELECT manifest_sha256 FROM resource_source_heads WHERE manifest_sha256 IS NOT NULL
          UNION SELECT digest FROM source_node_shards
        )
        SELECT count(*) FROM required LEFT JOIN source_objects o ON o.sha256=required.digest
        WHERE o.sha256 IS NULL""",
    ):
        raise ValueError("missing source object in database")


def inventory(site: str) -> dict[str, Any]:
    identity = query("app", "SELECT (to_regclass('public.offline_site') IS NOT NULL)::int")
    if identity and query("app", "SELECT to_json(identity) FROM offline_site") != site:
        raise ValueError("site identity mismatch")
    if query(
        "app",
        """SELECT count(*) FROM execution_runs
             WHERE state IN ('running','cancel_requested','awaiting_approval','unknown')""",
    ):
        raise ValueError("resolve active or unconfirmed runs before backup")
    workers = query(
        "app",
        """SELECT coalesce((SELECT json_agg(node ORDER BY node)
        FROM json_object_keys((SELECT value::json FROM settings
             WHERE key='execution.workers')) AS members(node)), '[]'::json)""",
    )
    placements = query(
        "app",
        """SELECT coalesce(json_agg(p ORDER BY agent_id), '[]'::json)
        FROM (SELECT agent_id, user_id, node_id, volume_name, version, state
              FROM execution_placements) p""",
    )
    if not workers or any(row["node_id"] not in workers for row in placements):
        raise ValueError("missing Worker topology or unknown placement owner")
    s3 = bool(os.environ.get("MOSSWORK_SOURCE_S3_BUCKET"))
    if not s3 and query(
        "app",
        """SELECT (to_regclass('shared_resource_versions') IS NOT NULL
                               AND to_regclass('knowledge_document_sources') IS NOT NULL)::int""",
    ):
        check_source_objects()
    return {
        "site": site,
        "workers": workers,
        "placements": placements,
        "schema": query("app", "SELECT version FROM _schema_version"),
        "s3": s3,
    }


def checkpoint(*, upgrade: bool = False) -> dict[str, Any]:
    tables = "pg_stat_user_tables"
    if upgrade:
        tables += (
            " WHERE NOT (schemaname='public' AND starts_with(relname,'moss_offline_upgrade_'))"
        )
    return {
        db: query(
            db,
            f"""
        SELECT json_build_object(
            'database', current_database(), 'version', current_setting('server_version'),
            'stats', current_setting('track_counts'), 'reset', stats_reset,
            'writes', (SELECT coalesce(sum(n_tup_ins+n_tup_upd+n_tup_del),0)
                       FROM {tables}))
        FROM pg_stat_database WHERE datname=current_database()""",
        )
        for db in DATABASES
    }


def components(plan: dict[str, Any]) -> list[str]:
    files = [f"role-{role}" for role in [*ROLES, *plan["workers"]]]
    files.extend(f"volume-{p['volume_name']}" for p in plan["placements"] if p["volume_name"])
    if plan.get("scope") == "upgrade-databases":
        files = []
    if any(not re.fullmatch(r"[a-z]+-[A-Za-z0-9][A-Za-z0-9_.-]*", f) for f in files) or len(
        set(files)
    ) != len(files):
        raise ValueError("invalid or duplicate role / volume name")
    if plan["s3"]:
        files.append("source-objects")
    return [f"{name}.tar.gz" for name in files] + [f"{db}.dump" for db in DATABASES]


def write_json(path: Path, data: Any) -> None:
    with path.open("x", encoding="utf-8") as stream:
        json.dump(data, stream, indent=2, sort_keys=True)


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def make_plan(site: str, out: Path) -> None:
    before = checkpoint()
    if any(db["stats"] != "on" for db in before.values()):
        raise ValueError("PostgreSQL track_counts must be enabled")
    plan = {
        "format": 1,
        "batch": uuid.uuid4().hex,
        "created": datetime.now(UTC).isoformat(),
        "databases": before,
        **inventory(site),
    }
    components(plan)
    write_json(out, plan)


def pack(root: Path, out: Path) -> None:
    if not root.is_dir() or out.resolve().is_relative_to(root.resolve()):
        raise ValueError(f"missing or recursive source directory: {root}")
    if out.name.startswith("volume-") and not any(root.iterdir()):
        raise ValueError(f"empty workspace volume: {root}")

    def checked(member: tarfile.TarInfo) -> tarfile.TarInfo:
        tarfile.data_filter(member, str(root.resolve()))
        return member

    with tarfile.open(out, "x:gz") as archive:
        archive.add(root.resolve(), arcname=".", filter=checked)


def receipt(plan: dict[str, Any], path: Path) -> dict[str, Any]:
    return {
        "component": path.name,
        "batch": plan["batch"],
        "plan_sha256": hashlib.sha256(json.dumps(plan, sort_keys=True).encode()).hexdigest(),
        "size": path.stat().st_size,
        "sha256": digest(path),
    }


def collect(plan: dict[str, Any], args: argparse.Namespace) -> None:
    files = components(plan)
    out = args.out
    out.mkdir(parents=True, exist_ok=True)
    if not (args.role or args.volume or args.databases):
        raise ValueError("specify --role, --volume or --databases")
    with tempfile.TemporaryDirectory(dir=out) as tmp:
        stage = Path(tmp)
        for kind, entries in (("role", args.role), ("volume", args.volume)):
            for entry in entries:
                key, _, source = entry.partition("=")
                name = f"{kind}-{key}.tar.gz"
                if name not in files or not source:
                    raise ValueError(f"invalid {kind}: {key}")
                pack(Path(source), stage / name)
        if args.databases:
            if any(plan[k] != v for k, v in inventory(plan["site"]).items()):
                raise ValueError("site inventory changed")
            for db in DATABASES:
                path = stage / f"{db}.dump"
                subprocess.run(
                    ["pg_dump", "-w", "-Fc", "-f", str(path)], env=pg_env(db), check=True
                )
                subprocess.run(
                    ["pg_restore", "--list", str(path)], stdout=subprocess.DEVNULL, check=True
                )
            if plan["s3"]:
                from octop.infra.backup.source_store import export_objects
                from octop.infra.db.pool import PostgresPool

                root = stage / "objects"
                with closing(PostgresPool(database_url("app"))) as pool:
                    export_objects(root, pool)
                pack(root, stage / "source-objects.tar.gz")
            if checkpoint() != plan["databases"]:
                raise ValueError("database changed during backup, stop writers and re-plan")
        for path in stage.iterdir():
            if path.is_file():
                os.link(path, out / path.name)
                write_json(out / f"{path.name}.json", receipt(plan, path))


def verify(plan: dict[str, Any], root: Path) -> None:
    failures = []
    for name in components(plan):
        path = root / name
        record = root / f"{name}.json"
        try:
            if (
                path.is_symlink()
                or record.is_symlink()
                or not path.is_file()
                or not path.stat().st_size
                or json.loads(record.read_bytes()) != receipt(plan, path)
            ):
                failures.append(name)
        except (OSError, ValueError):
            failures.append(name)
    if failures:
        raise ValueError("missing, corrupt or wrong batch: " + ", ".join(failures))


def restore(plan: dict[str, Any], args: argparse.Namespace) -> None:
    verify(plan, args.input)
    target = args.target
    if args.databases:
        if bool(os.environ.get("MOSSWORK_SOURCE_S3_BUCKET")) != plan["s3"]:
            raise ValueError("source object backend mismatch")
        for db in DATABASES:
            if query(
                db,
                """SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
                       WHERE n.nspname NOT LIKE 'pg_%' AND n.nspname <> 'information_schema'""",
            ):
                raise ValueError(f"restore requires an empty database: {db}")
    target.mkdir(parents=True, exist_ok=False)
    for name in components(plan):
        if name.endswith(".tar.gz"):
            with tarfile.open(args.input / name, "r:gz") as archive:
                archive.extractall(target / name.removesuffix(".tar.gz"), filter="data")
    if args.databases:
        if plan["s3"]:
            from octop.infra.backup.source_store import import_objects
            from octop.infra.db.pool import PostgresPool

            with closing(PostgresPool(database_url("app"), min_size=0)) as db_pool:
                import_objects(target / "source-objects", db_pool)
        for db in DATABASES:
            env = pg_env(db)
            subprocess.run(
                [
                    "pg_restore",
                    "-w",
                    "--single-transaction",
                    "--no-owner",
                    "--no-acl",
                    "-d",
                    env["PGDATABASE"],
                    str(args.input / f"{db}.dump"),
                ],
                env=env,
                check=True,
            )
        if any(plan[k] != v for k, v in inventory(plan["site"]).items()):
            raise ValueError("restored site identity or placements mismatch")
        # Copied leases and reports cannot prove liveness on the new site.
        # Keep the incarnation, stop evidence and placement fences intact.
        query(
            "app",
            """UPDATE execution_nodes SET lease_until=0;
              DELETE FROM settings WHERE key LIKE 'execution.plugin-report.%';
              SELECT 1""",
        )
    write_json(target / "restore.json", {"batch": plan["batch"], "databases": args.databases})


def main() -> None:
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    build = commands.add_parser("plan")
    build.add_argument("--site", required=True)
    build.add_argument("--out", type=Path, required=True)
    gather = commands.add_parser("collect")
    gather.add_argument("--out", type=Path, required=True)
    gather.add_argument("--role", action="append", default=[], metavar="NODE=DIR")
    gather.add_argument("--volume", action="append", default=[], metavar="NAME=DIR")
    check = commands.add_parser("verify")
    recover = commands.add_parser("restore")
    recover.add_argument("--target", type=Path, required=True)
    for cmd in (check, recover):
        cmd.add_argument("--input", type=Path, required=True)
    for cmd in (gather, recover):
        cmd.add_argument("--databases", action="store_true")
    for cmd in (gather, check, recover):
        cmd.add_argument("--plan", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "plan":
        make_plan(args.site, args.out)
    else:
        plan = json.loads(args.plan.read_bytes())
        if plan.get("format") != 1:
            raise ValueError("unsupported backup format")
        if args.command == "collect":
            collect(plan, args)
        elif args.command == "verify":
            verify(plan, args.input)
        else:
            restore(plan, args)
    print(f"{args.command} OK")


if __name__ == "__main__":
    main()
