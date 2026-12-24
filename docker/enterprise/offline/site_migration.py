"""Coordinate an offline site's resource migration through the business database."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Any

from migrate_resources import Json, _shared, chunk_sizes, digest, inventory, plan, scan

from octop.config import load_config
from octop.infra.db.factory import open_database
from octop.infra.db.migrate import _current_version, _max_discovered_version
from octop.infra.db.services import SharedServices, build_shared_services
from octop.infra.execution.roles import _revoked_workers, require_resources_migrated
from octop.infra.shared_resources import CHUNK_SIZE, SharedResources, describe_tree
from octop.infra.utils.paths import PathLayout
from octop.infra.utils.ulid import new_ulid

WAITING = 75


class _BoundPool:
    """Use the same transaction for all catalog writes and the completion receipt."""

    dialect = "postgresql"

    def __init__(self, conn: Any):
        self.conn = conn

    @contextmanager
    def connect(self) -> Iterator[Any]:
        yield self.conn

    transaction = connect

    def close(self) -> None:
        pass


def stopped(conn: Any, nodes: list[str]) -> None:
    rows = conn.execute(
        "SELECT n.node_id FROM execution_nodes n JOIN execution_stops s "
        "ON s.node_id=n.node_id AND s.incarnation=n.incarnation "
        "WHERE n.role='worker' AND n.state='stopped'"
    ).fetchall()
    missing = set(nodes) - {r[0] for r in rows}
    if missing:
        raise ValueError(f"missing Worker stop proof: {sorted(missing)}")
    if conn.execute(
        "SELECT 1 FROM execution_runs WHERE state IN "
        "('running','cancel_requested','awaiting_approval','unknown') LIMIT 1"
    ).fetchone():
        raise ValueError("resolve in-flight or unconfirmed tasks before migration")


def ensure_quota(services: SharedServices, items: Json) -> None:
    store = SharedResources(services)
    if store.objects.bucket:
        return
    missing = chunk_sizes(items)
    if not missing:
        return
    repo = store.objects.repo
    with services.db.connect() as conn:
        for row in conn.execute(
            "SELECT sha256 FROM source_objects WHERE sha256=ANY(?)", (list(missing),)
        ):
            missing.pop(row[0])
        usage = conn.execute(
            "SELECT used_bytes,object_count FROM source_object_budget WHERE id=1"
        ).fetchone()
        limits = {
            row[0]: int(row[1])
            for row in conn.execute(
                "SELECT key,value FROM settings WHERE key IN "
                "('source_objects.max_bytes','source_objects.max_count')"
            )
        }
    size = usage[0] + sum(missing.values()) - limits.get("source_objects.max_bytes", repo.max_bytes)
    count = usage[1] + len(missing) - limits.get("source_objects.max_count", repo.max_count)
    if size > 0 or count > 0:
        raise ValueError(
            f"source object quota short by {max(size, 0)} bytes, {max(count, 0)} objects"
        )


def upload(services: SharedServices, node: str, report: Json, original: Json) -> None:
    # Recheck every copy, including those not selected as the authoritative source.
    if scan(services, node)["items"] != original:
        raise ValueError(f"{node}: resource changed since scan")
    catalog = inventory(services)
    for name, item in report["items"].items():
        if item.get("node") != node or item["state"] != "ready":
            continue
        path = catalog[name][1]
        with tempfile.TemporaryDirectory() as scratch:
            store = SharedResources(services, root=Path(scratch))
            data = (
                store.put_file(path)
                if name.startswith("knowledge:")
                else describe_tree(path, store.put_file)
            )
            if data != item["manifest"]:
                raise ValueError(f"{node} {name}: resource changed during upload")


def verify_files(store: SharedResources, name: str, manifest: Json) -> None:
    """Read the authoritative bytes, never the cache on the source Worker."""
    files = [manifest] if name.startswith("knowledge:") else manifest.values()
    for file in files:
        if file is None:
            continue
        length = 0
        sha = hashlib.sha256()
        for chunk in file["chunks"]:
            block = store.objects.download(chunk, CHUNK_SIZE)
            if len(block) != min(CHUNK_SIZE, file["size"] - length):
                raise ValueError(f"{name}: invalid chunk length")
            sha.update(block)
            length += len(block)
        if length != file["size"] or sha.hexdigest() != file["sha256"]:
            raise ValueError(f"{name}: content verification failed")


class Migration:
    def __init__(
        self,
        services: SharedServices,
        site: str,
        bundle: str,
        *,
        source: str = "",
        backup_id: str = "",
    ):
        if services.db.dialect != "postgresql" or not re.fullmatch("[a-f0-9]{64}", bundle):
            raise ValueError("requires a multi-role PostgreSQL site and bundle SHA-256")
        self.s = services
        self.db = services.db
        self.site = site
        self.bundle = bundle
        self.source = source
        self.backup_id = backup_id
        self.version = _current_version(self.db)
        self.target = _max_discovered_version(self.db.dialect)
        if not 48 <= self.version <= self.target:
            raise ValueError(
                f"unsupported source database version {self.version}, expected 48..{self.target}. "
                "For an empty database use a fresh install"
            )
        self.topology = services.execution_repo.topology()
        self.workers = sorted(self.topology)

    def _identity(self, conn: Any) -> str:
        if not conn.execute("SELECT to_regclass('public.offline_site')").fetchone()[0]:
            raise ValueError("missing site identity")
        row = conn.execute("SELECT identity FROM offline_site").fetchone()
        if not row or row[0] != self.site:
            raise ValueError("wrong site database")
        row = conn.execute("SELECT value FROM settings WHERE key='execution.workers'").fetchone()
        topology = json.loads(row[0]) if row else {}
        dynamic = os.getenv("MOSSWORK_DYNAMIC_WORKERS") == "1"
        configured = None if dynamic else os.getenv("MOSSWORK_WORKER_URLS")
        if (
            not row
            or (not topology and not dynamic)
            or topology != self.topology
            or (configured is not None and json.loads(configured) != topology)
        ):
            raise ValueError("missing or changed Worker topology")
        return digest(
            [
                topology,
                os.getenv("MOSSWORK_SOURCE_S3_BUCKET"),
                os.getenv("MOSSWORK_SOURCE_S3_ENDPOINT"),
            ]
        )

    def _state(self, conn: Any, *, lock: bool = False) -> Json:
        if not conn.execute("SELECT to_regclass('public.offline_resource_migration')").fetchone()[
            0
        ]:
            return {"state": "absent"}
        row = conn.execute(
            "SELECT * FROM offline_resource_migration WHERE singleton=1"
            + (" FOR UPDATE" if lock else "")
        ).fetchone()
        if not row:
            return {"state": "absent"}
        return dict(row)

    def begin(self, source: str, backup_id: str = "", *, prepare: bool = False) -> None:
        if not prepare and self.version != self.target:
            raise ValueError("upgrade the database schema before resource import")
        with self.db.transaction() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(1719071021)")
            topology = self._identity(conn)
            previous = self._state(conn, lock=True)
            if previous["state"] != "absent":
                same = (previous["site"], previous["bundle"], previous["topology"]) == (
                    self.site,
                    self.bundle,
                    topology,
                )
                if (previous["state"] != "complete" or previous["bundle"] == self.bundle) and (
                    not same or previous["source"] != source or previous["backup_id"] != backup_id
                ):
                    raise ValueError(
                        "resume the original site upgrade with the same release, backup ID and Worker topology"
                    )
                if previous["state"] == "complete" and same:
                    if self.version != self.target:
                        raise ValueError("completed batch has an unexpected database version")
                    return
            stopped(conn, self.workers)
            if prepare or previous["state"] in {"scan", "upload"}:
                return
            conn.execute("""CREATE TABLE IF NOT EXISTS offline_resource_migration (
                singleton INTEGER PRIMARY KEY CHECK (singleton=1), batch TEXT NOT NULL,
                site TEXT NOT NULL, bundle TEXT NOT NULL, source TEXT NOT NULL, topology TEXT NOT NULL,
                backup_id TEXT NOT NULL,
                state TEXT NOT NULL, approval TEXT NOT NULL DEFAULT '', error TEXT NOT NULL DEFAULT '',
                updated_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp())""")
            conn.execute("""CREATE TABLE IF NOT EXISTS offline_resource_reports (
                node TEXT NOT NULL, item TEXT NOT NULL, payload TEXT NOT NULL, PRIMARY KEY(node,item))""")
            conn.execute("DELETE FROM offline_resource_reports")
            conn.execute("DELETE FROM offline_resource_migration")
            conn.execute(
                "INSERT INTO offline_resource_migration(singleton,batch,site,bundle,source,topology,backup_id,state) "
                "VALUES(1,?,?,?,?,?,?,'scan')",
                (new_ulid(), self.site, self.bundle, source, topology, backup_id),
            )

    def health(self) -> int:
        expected = set(self.workers) - _revoked_workers()
        with self.db.connect() as conn:
            self._identity(conn)
            alive = {
                row[0]
                for row in conn.execute(
                    "SELECT node_id FROM execution_nodes WHERE role='worker' AND state='ready' "
                    "AND lease_until > EXTRACT(EPOCH FROM clock_timestamp())::bigint"
                )
            }
            counts = {
                row[0]: row[1]
                for row in conn.execute(
                    "SELECT status,COUNT(*) FROM knowledge_documents WHERE is_dir=0 GROUP BY status"
                )
            }
            invalid = [
                (row[0], row[1])
                for row in conn.execute(
                    "SELECT d.kb_id,d.document_id FROM knowledge_documents d "
                    "LEFT JOIN knowledge_document_sources s ON s.document_id=d.document_id "
                    "LEFT JOIN knowledge_index_profiles p ON p.kb_id=d.kb_id "
                    "WHERE d.is_dir=0 AND (d.status='failed' OR (d.status='ready' AND "
                    "(d.chunk_count<1 OR COALESCE(p.profile,'')='' OR d.chunk_count <> "
                    "(SELECT COUNT(*) FROM knowledge_document_chunks c "
                    "WHERE c.document_id=d.document_id AND c.revision=s.revision)))) LIMIT 10"
                )
            ]
        waiting = sorted(expected - alive)
        print(json.dumps({"waiting_for": waiting, "knowledge": counts, "invalid_indexes": invalid}))
        return WAITING if waiting or invalid or set(counts) - {"ready"} else 0

    def status(self) -> Json:
        with self.db.connect() as conn:
            row = self._state(conn)
            if row["state"] == "absent":
                return row
            if row["bundle"] != self.bundle and row["state"] == "complete":
                return {"state": "absent"}
            if self.source and row["source"] != self.source:
                raise ValueError("wrong source version, resume with the original release")
            if self.backup_id and row["backup_id"] != self.backup_id:
                raise ValueError("wrong backup ID, resume with the original backup ID")
            if (
                row["site"] != self.site
                or row["bundle"] != self.bundle
                or row["topology"] != self._identity(conn)
            ):
                raise ValueError("site, bundle or topology differs from migration batch")
            if row["state"] in {"scan", "upload"}:
                done = {
                    r[0]
                    for r in conn.execute(
                        "SELECT node FROM offline_resource_reports WHERE item='' AND payload=?",
                        (row["state"],),
                    )
                }
                row["waiting_for"] = sorted(set(self.workers) - done)
            if row["state"] == "complete":
                row["verified"] = conn.execute(
                    "SELECT COUNT(*) FROM offline_resource_reports WHERE node=''"
                ).fetchone()[0]
            return row

    @contextmanager
    def _guard(self, row: Json) -> Iterator[Any]:
        with self.db.transaction() as conn:
            actual = self._state(conn, lock=True)
            if (
                actual.get("batch") != row["batch"]
                or actual["state"] != row["state"]
                or actual["topology"] != self._identity(conn)
            ):
                raise ValueError("migration batch or stage changed")
            yield conn
            conn.execute("UPDATE offline_resource_migration SET updated_at=clock_timestamp()")

    def _scans(self) -> list[Json]:
        result: dict[str, Json] = {node: {} for node in self.workers}
        with self.db.connect() as conn:
            cursor = conn.execute(
                "SELECT node,item,payload FROM offline_resource_reports WHERE item<>''"
            )
            while rows := cursor.fetchmany(128):
                for row in rows:
                    result[row["node"]][row["item"]] = json.loads(row["payload"])
        return [
            {"node": node, "workers": self.workers, "items": items}
            for node, items in result.items()
        ]

    def _plan(self, row: Json) -> tuple[Json, list[Json]]:
        scans = self._scans()
        report = plan(scans) if scans else {"workers": [], "items": {}}
        for name, item in report["items"].items():
            if item["state"] not in ("ready", "shared", "withdrawn"):
                raise ValueError(
                    f"{name}: {item['state']}, nodes={sorted(item['copies'])}, errors={item['errors']}"
                )
        if row["state"] == "upload" and row["approval"] != digest(report):
            raise ValueError("changed migration plan")
        return report, scans

    def worker(self, row: Json, node: str) -> None:
        if node not in self.workers:
            raise ValueError("not a configured Worker")
        if node not in row["waiting_for"]:
            return
        if row["state"] == "scan":
            scanned = scan(self.s, node)
            with self._guard(row) as conn:
                conn.execute("DELETE FROM offline_resource_reports WHERE node=?", (node,))
                conn.executemany(
                    "INSERT INTO offline_resource_reports(node,item,payload) VALUES(?,?,?)",
                    [(node, key, json.dumps(value)) for key, value in scanned["items"].items()],
                )
                conn.execute("INSERT INTO offline_resource_reports VALUES(?,'','scan')", (node,))
        else:
            report, scans = self._plan(row)
            upload(self.s, node, report, scans[self.workers.index(node)]["items"])
            with self._guard(row) as conn:
                conn.execute(
                    "UPDATE offline_resource_reports SET payload='upload' WHERE node=? AND item=''",
                    (node,),
                )

    def control(self, row: Json) -> None:
        if row["waiting_for"]:
            return
        report, scans = self._plan(row)
        if row["state"] == "scan":
            ensure_quota(self.s, report["items"])
            with self._guard(row) as conn:
                stopped(conn, self.workers)
                conn.execute(
                    "UPDATE offline_resource_migration SET approval=?,state='upload'",
                    (digest(report),),
                )
            return
        old = scans[0]["items"] if scans else {}
        store = SharedResources(self.s)
        for name, item in report["items"].items():
            kind, key = name.split(":", 1)
            if item["state"] == "withdrawn":
                continue
            if item["state"] == "ready":
                manifest = item["manifest"]
            elif kind == "knowledge":
                manifest = self.s.knowledge_repo.source_manifest(key)
            else:
                version = store.version(kind, key)
                manifest = (
                    json.loads(store.versions.manifest(kind, key, version)) if version else None
                )
            if (
                manifest is None
                or item["state"] == "shared"
                and digest(manifest) != old[name]["shared"]
            ):
                raise ValueError(f"{name}: shared version changed")
            verify_files(store, name, manifest)
        self._commit(row, report, old)

    def _commit(self, row: Json, report: Json, old: Json) -> None:
        with self._guard(row) as conn:
            # Only metadata changes occur under these locks; all object I/O has finished.
            conn.execute(
                "LOCK TABLE skill_packages,published_experts,knowledge_documents,"
                "shared_resource_heads,knowledge_document_sources IN SHARE ROW EXCLUSIVE MODE"
            )
            stopped(conn, self.workers)
            s = build_shared_services(db=_BoundPool(conn), paths=self.s.paths, config=self.s.config)
            catalog = inventory(s)
            if catalog.keys() != old.keys():
                raise ValueError("resource catalog changed")
            store = SharedResources(s)
            for name, (record, _) in catalog.items():
                kind, key = name.split(":", 1)
                if (
                    digest(asdict(record)) != old[name]["metadata"]
                    or _shared(s, store, kind, key) != old[name]["shared"]
                ):
                    raise ValueError(f"{name}: resource catalog changed")
                item = report["items"][name]
                if item["state"] != "ready":
                    continue
                manifest = item["manifest"]
                if kind == "knowledge":
                    s.knowledge_repo.replace_source(record, manifest, importing=True)
                elif not store.versions.switch(
                    kind, key, None, new_ulid(), json.dumps(manifest), None
                ):
                    raise ValueError(f"{name}: concurrent publication")
            conn.execute("UPDATE offline_resource_migration SET state='complete'")
            require_resources_migrated(s.db)
            conn.execute("DELETE FROM offline_resource_reports")
            conn.executemany(
                "INSERT INTO offline_resource_reports(node,item,payload) VALUES('',?,?)",
                [
                    (
                        name,
                        json.dumps(
                            {
                                "result": "imported" if item["state"] == "ready" else item["state"],
                                "source": item.get("node"),
                                "digest": digest(item["manifest"])
                                if item["state"] == "ready"
                                else old[name]["shared"],
                            }
                        ),
                    )
                    for name, item in report["items"].items()
                ],
            )

    def run(self, node: str | None, timeout: int) -> int:
        deadline = time.monotonic() + timeout
        previous = None
        while True:
            row = self.status()
            progress = (row["state"], row.get("waiting_for"))
            if previous != progress:
                print(json.dumps(row, default=str), flush=True)
                previous = progress
            if row["state"] == "complete":
                require_resources_migrated(self.db)
                return 0
            if row["state"] == "failed":
                raise ValueError(row["error"])
            if row["state"] != "absent":
                try:
                    if node is None:
                        self.control(row)
                    else:
                        self.worker(row, node)
                except Exception as exc:
                    with self._guard(row) as conn:
                        detail = (
                            str(exc)
                            if isinstance(exc, (ValueError, OSError))
                            else type(exc).__name__
                        )
                        conn.execute(
                            "UPDATE offline_resource_migration SET state='failed',error=?",
                            (f"{node or 'control'}: {detail}"[:1000],),
                        )
                    raise
            if time.monotonic() >= deadline:
                return WAITING
            time.sleep(2)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action",
        choices=["prepare", "begin", "worker", "control", "check", "ready", "status", "health"],
    )
    parser.add_argument("--site", required=True)
    parser.add_argument("--bundle", required=True)
    parser.add_argument("--source", default="")
    parser.add_argument("--backup-id", default="")
    parser.add_argument("--timeout", type=int, default=3600)
    args = parser.parse_args()
    if args.action not in {"check", "status"} and not (args.source and args.backup_id):
        parser.error("provide --source and --backup-id for this upgrade")
    if (
        args.action in {"prepare", "begin"}
        and not os.getenv("MOSSWORK_WORKER_URLS")
        and os.getenv("MOSSWORK_DYNAMIC_WORKERS") != "1"
    ):
        raise ValueError("missing configured Worker topology on Control")
    paths = PathLayout.from_env()
    # load_config creates a file on first use. A legacy Worker can have no
    # config.json, and its entire data root must stay read-only while scanning.
    with tempfile.TemporaryDirectory() as scratch:
        config = load_config(
            paths.config if paths.config.exists() else Path(scratch) / "config.json"
        )
    if not config.database.is_postgresql:
        raise ValueError("offline resource migration requires PostgreSQL")
    db = open_database(config, paths)
    try:
        services = build_shared_services(db=db, paths=paths, config=config)
        migration = Migration(
            services, args.site, args.bundle, source=args.source, backup_id=args.backup_id
        )
        if args.action in {"prepare", "begin"}:
            migration.begin(args.source, args.backup_id, prepare=args.action == "prepare")
        elif args.action == "status":
            print(json.dumps(migration.status(), default=str))
        elif args.action in ("check", "ready", "health"):
            if args.action == "check":
                with db.connect() as conn:
                    migration._identity(conn)
            else:
                row = migration.status()
                if row["state"] == "failed":
                    raise ValueError(row["error"])
                if row["state"] != "complete":
                    return WAITING
            try:
                require_resources_migrated(db)
            except ValueError as exc:
                print(str(exc), file=sys.stderr)
                return WAITING
            if args.action == "health":
                return migration.health()
        else:
            return migration.run(
                os.environ["MOSSWORK_NODE_ID"] if args.action == "worker" else None, args.timeout
            )
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, OSError) as error:
        raise SystemExit(str(error)) from None
