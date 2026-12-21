"""Independent Worker collection must fail closed on omissions and mixed batches."""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import pytest

spec = importlib.util.spec_from_file_location(
    "site_backup", Path(__file__).resolve().parents[3] / "docker/enterprise/offline/site_backup.py"
)
backup = importlib.util.module_from_spec(spec)
spec.loader.exec_module(backup)


@pytest.fixture
def plan():
    return {
        "batch": "one",
        "site": "local",
        "s3": False,
        "workers": ["worker-a", "worker-b"],
        "placements": [{"node_id": "worker-b", "volume_name": "work-1"}],
        "databases": {"app": {"writes": 3}, "im": {"writes": 1}},
    }


def gather(plan, root, roles=(), volumes=(), databases=False):
    backup.collect(
        plan, argparse.Namespace(out=root, role=roles, volume=volumes, databases=databases)
    )


def pg_tools(plan, monkeypatch):
    monkeypatch.setattr(backup, "inventory", lambda site: {"site": site})
    monkeypatch.setattr(backup, "checkpoint", lambda: plan["databases"])
    monkeypatch.setattr(backup, "pg_env", lambda name: {"PGDATABASE": name})

    def run(cmd, **kwargs):
        if cmd[0] == "pg_dump":
            Path(cmd[-1]).write_text("database", encoding="ascii")

    monkeypatch.setattr(backup.subprocess, "run", run)


def test_separate_workers_and_restore(tmp_path, plan, monkeypatch):
    pg_tools(plan, monkeypatch)
    root = tmp_path / "collection"
    data = tmp_path / "src"
    data.mkdir()
    (data / "file").write_text("original", encoding="utf-8")
    gather(plan, root, roles=[f"{name}={data}" for name in (*backup.ROLES, "worker-a")])
    gather(plan, root, databases=True)
    with pytest.raises(ValueError, match="worker-b"):
        backup.verify(plan, root)
    gather(plan, root, roles=[f"worker-b={data}"])
    with pytest.raises(ValueError, match="work-1"):
        backup.verify(plan, root)
    gather(plan, root, volumes=[f"work-1={data}"])
    backup.verify(plan, root)
    with pytest.raises(ValueError, match="wrong batch"):
        backup.verify({**plan, "batch": "two"}, root)
    target = tmp_path / "isolated"
    args = argparse.Namespace(input=root, target=target, databases=False)
    backup.restore(plan, args)
    assert (target / "volume-work-1" / "file").read_text() == "original"
    assert (target / "role-worker-b" / "file").read_text() == "original"
    assert not json.loads((target / "restore.json").read_bytes())["databases"]
    with pytest.raises(FileExistsError):
        backup.restore(plan, args)
    args.target = tmp_path / "recovery"
    monkeypatch.setattr(backup, "query", lambda *a: 1)
    args.databases = True
    with pytest.raises(ValueError, match="empty database"):
        backup.restore(plan, args)
    (root / "app.dump").write_bytes(b"broken")
    with pytest.raises(ValueError, match="app.dump"):
        backup.restore(plan, args)
    assert not args.target.exists()


def test_database_writes_abort_both_dumps(tmp_path, plan, monkeypatch):
    pg_tools(plan, monkeypatch)
    monkeypatch.setattr(backup, "checkpoint", lambda: {"app": {"writes": 4}})
    with pytest.raises(ValueError, match="database changed"):
        gather(plan, tmp_path, databases=True)
    assert not list(tmp_path.iterdir())


def test_missing_empty_recursive_or_unexpected_volume(tmp_path, plan):
    root = tmp_path / "out"
    data = tmp_path / "empty"
    data.mkdir()
    for item in [
        f"work-1={data}",
        f"work-1={tmp_path}",
        f"work-1={data / 'absent'}",
        f"../bad={data}",
    ]:
        with pytest.raises(ValueError):
            gather(plan, root, volumes=[item])
    assert not list(root.iterdir())


def test_pg_credentials_in_env_only(monkeypatch):
    monkeypatch.setenv(
        "MOSSWORK_DATABASE_URL", "postgres://user:p%40ss@db:9999/site?sslmode=require"
    )
    env = backup.pg_env("app")
    assert env["PGPASSWORD"] == "p@ss"
    assert env["PGDATABASE"] == "site"
    assert env["PGSSLMODE"] == "require"
    assert "MOSSWORK_DATABASE_URL" not in env


def test_two_database_recovery(tmp_path, monkeypatch):
    import psycopg
    from psycopg import sql

    from octop.infra.backup.source_store import export_objects
    from octop.infra.db.migrate import run_migrations
    from octop.infra.db.pool import PostgresPool

    url = os.getenv("MOSSWORK_IM_TEST_DATABASE_URL", "")
    if not url.startswith(("postgresql://", "postgres://")):
        pytest.skip("dedicated temporary PostgreSQL admin URL required")
    monkeypatch.delenv("MOSSWORK_SOURCE_S3_BUCKET", raising=False)
    parts = urlsplit(url)
    names = ["site_" + uuid.uuid4().hex[:16] for _ in range(4)]
    urls = [f"{parts.scheme}://{parts.netloc}/{name}?{parts.query}" for name in names]
    with psycopg.connect(url, autocommit=True) as admin:
        try:
            for name in names:
                admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
            monkeypatch.setenv("MOSSWORK_DATABASE_URL", urls[0])
            monkeypatch.setenv("MOSSWORK_IM_DATABASE_URL", urls[1])
            pool = PostgresPool(urls[0])
            try:
                run_migrations(pool)
                with pool.connect() as conn:
                    conn.execute(
                        "INSERT INTO settings (key,value) VALUES ('execution.workers', ?)",
                        (json.dumps({"worker-a": "a", "worker-b": "b"}),),
                    )
                    conn.execute("""INSERT INTO execution_nodes
                        (node_id,incarnation,role,state,lease_until,updated_at)
                        VALUES ('worker-a','old','worker','ready',9999999999999,1)""")
                    conn.execute("""INSERT INTO settings(key,value)
                        VALUES ('execution.plugin-report.worker-a','{}')""")
                    content = b"skill"
                    digest = hashlib.sha256(content).hexdigest()
                    conn.execute(
                        "INSERT INTO source_objects(sha256, content) VALUES (?, ?)",
                        (digest, content),
                    )
                    file = {"sha256": digest, "size": len(content), "chunks": [digest]}
                    conn.execute(
                        """INSERT INTO shared_resource_versions
                        (version,kind,resource_id,manifest,created_at)
                        VALUES ('v1','skill_package','test',?,1)""",
                        (json.dumps({"SKILL.md": file}),),
                    )
                assert export_objects(tmp_path / "objects", pool) == "database"
            finally:
                pool.close()
            with psycopg.connect(urls[1]) as conn:
                conn.execute("CREATE TABLE media(name text)")
                conn.execute("INSERT INTO media VALUES ('message')")
            backup.make_plan("local", tmp_path / "plan.json")
            plan = json.loads((tmp_path / "plan.json").read_bytes())
            assert plan["workers"] == ["worker-a", "worker-b"]
            data = tmp_path / "data"
            data.mkdir()
            (data / "sample").write_bytes(b"example")
            root = tmp_path / "collection"
            gather(
                plan, root, roles=[f"{role}={data}" for role in (*backup.ROLES, *plan["workers"])]
            )
            gather(plan, root, databases=True)
            monkeypatch.setenv("MOSSWORK_DATABASE_URL", urls[2])
            monkeypatch.setenv("MOSSWORK_IM_DATABASE_URL", urls[3])
            target = tmp_path / "isolated"
            backup.restore(plan, argparse.Namespace(input=root, target=target, databases=True))
            assert backup.inventory("local")["workers"] == plan["workers"]
            assert backup.query("app", "SELECT to_json(sha256) FROM source_objects") == digest
            assert backup.query(
                "app",
                """SELECT json_build_array(state,lease_until,incarnation)
                    FROM execution_nodes WHERE node_id='worker-a'""",
            ) == ["ready", 0, "old"]
            assert (
                backup.query(
                    "app",
                    """SELECT count(*) FROM settings
                    WHERE key LIKE 'execution.plugin-report.%'""",
                )
                == 0
            )
            assert backup.query("im", "SELECT to_json(name) FROM media") == "message"
            assert (target / "role-worker-b" / "sample").read_bytes() == b"example"
        finally:
            for name in names:
                admin.execute(
                    sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name))
                )
