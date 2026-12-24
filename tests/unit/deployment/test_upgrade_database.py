"""Qualify automatic database capture and restore on two independent PostgreSQL databases."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import uuid
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

import psycopg
import pytest
from psycopg import sql

from octop.infra.db import migrate
from octop.infra.db.pool import PostgresPool
from octop.infra.users.source_publication_objects import SourceObjects

OFFLINE = Path(__file__).resolve().parents[3] / "docker/enterprise/offline"


@pytest.fixture
def databases(tmp_path, monkeypatch):
    url = os.getenv("MOSSWORK_IM_TEST_DATABASE_URL")
    if not url:
        pytest.skip("dedicated temporary PostgreSQL admin URL required")
    monkeypatch.syspath_prepend(str(OFFLINE))
    for key in (
        "MOSSWORK_SOURCE_S3_BUCKET",
        "MOSSWORK_OFFLINE_PG_FINGERPRINT",
        "MOSSWORK_WORKER_URLS",
    ):
        monkeypatch.delenv(key, raising=False)
    names = ["upgrade_" + uuid.uuid4().hex[:16] for _ in range(4)]
    parts = urlsplit(url)
    urls = [f"{parts.scheme}://{parts.netloc}/{name}?{parts.query}" for name in names]
    with psycopg.connect(url, autocommit=True) as admin:
        try:
            for name in names:
                admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
            for var, dsn in zip(
                ("MOSSWORK_DATABASE_URL", "MOSSWORK_IM_DATABASE_URL"), urls[:2], strict=True
            ):
                secret = tmp_path / var
                secret.write_text(dsn + "\n")
                monkeypatch.setenv(var + "_FILE", str(secret))
                monkeypatch.delenv(var, raising=False)
            with closing(PostgresPool(urls[0])) as pool, monkeypatch.context() as legacy:
                old = [item for item in migrate._discover(pool.dialect) if item[0] <= 48]
                legacy.setattr(migrate, "_discover", lambda dialect: old)
                migrate.run_migrations(pool)
            with psycopg.connect(urls[0]) as conn:
                conn.execute("""CREATE TABLE offline_site(identity text);
                    INSERT INTO offline_site VALUES ('office');
                    INSERT INTO settings(key,value) VALUES ('execution.workers','{"w":"http://w"}');
                    INSERT INTO agents(agent_id,name,created_at,updated_at) VALUES ('one','one',0,0);
                    INSERT INTO execution_placements
                       (agent_id,instance_id,user_id,node_id,volume_name,version,state)
                       VALUES ('one',1,1,'w','volume-1',1,'active');
                    CREATE TABLE moss_offline_upgrade_reports(id INT)""")
            with psycopg.connect(urls[1]) as conn:
                conn.execute("""CREATE TABLE schema_migrations(version INT);
                    CREATE TABLE messages(body text);
                    INSERT INTO messages VALUES ('old message');
                    CREATE TABLE moss_offline_upgrade_reports(id INT)""")
            yield urls
        finally:
            for name in names:
                admin.execute(
                    sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name))
                )


def cli(command, output, *, site="office", batch="one"):
    return subprocess.run(
        [
            sys.executable,
            OFFLINE / "upgrade_database.py",
            command,
            "--site",
            site,
            "--batch",
            batch,
            "--output",
            output,
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )


def test_read_only_preflight_and_worker_volume_list(databases, tmp_path, monkeypatch):
    out = tmp_path / "out"
    with psycopg.connect(databases[0], autocommit=True) as conn:
        conn.execute("""INSERT INTO execution_runs(run_id,user_id,agent_id,thread_id,operation,
                     request_key,request_json,state,created_at,updated_at)
                     VALUES ('task-1',1,'one','thread','chat','key','{}','running',0,0)""")
        result = cli("preflight", out)
        assert result.returncode == 0, result.stderr
        assert int(result.stdout) > 0
        assert "active" in cli("backup", out).stderr
        assert "wrong site" in cli("preflight", out, site="elsewhere").stderr
        conn.execute("UPDATE execution_runs SET state='unknown'")
        result = cli("preflight", out)
        assert result.returncode and "task-1" in result.stderr
        assert conn.execute("SELECT state FROM execution_runs").fetchone() == ("unknown",)
        conn.execute("UPDATE execution_runs SET state='completed'")
        conn.execute("UPDATE _schema_version SET version=47")
        assert "unsupported schema" in cli("preflight", out).stderr
        conn.execute("UPDATE _schema_version SET version=48")
        monkeypatch.setenv("PATH", str(tmp_path))
        assert "pg_dump" in cli("preflight", out).stderr
        monkeypatch.delenv("MOSSWORK_IM_DATABASE_URL_FILE")
        result = cli("volumes", out)
        assert result.returncode == 0, result.stderr
        assert result.stdout == "w\tvolume-1\tone\n"
    assert not out.exists()


def test_upgrade_backup_and_restore(databases, tmp_path, monkeypatch):
    import site_backup
    import upgrade_database

    out = tmp_path / "out"
    archive = out / "databases"
    export = upgrade_database.export_source_objects

    def report(stage, plan):
        for dsn in databases[:2]:
            with psycopg.connect(dsn) as conn:
                conn.execute("INSERT INTO moss_offline_upgrade_reports VALUES (1)")
        export(stage, plan)

    monkeypatch.setattr(upgrade_database, "export_source_objects", report)
    upgrade_database.snapshot("office", "one", out)
    plan = json.loads((archive / "plan.json").read_bytes())
    assert plan["schema"] == 48
    assert plan["placements"][0]["volume_name"] == "volume-1"
    result = cli("backup", out)
    assert result.returncode == 0, result.stderr
    assert plan == json.loads((archive / "plan.json").read_bytes())
    assert "wrong site or backup batch" in cli("backup", out, batch="two").stderr
    with monkeypatch.context() as recovery:
        for var, dsn in zip(site_backup.DATABASES.values(), databases[2:], strict=True):
            secret = tmp_path / f"recovery-{var}"
            secret.write_text(dsn + "\n")
            recovery.setenv(var + "_FILE", str(secret))
        site_backup.restore(
            plan, argparse.Namespace(input=archive, target=tmp_path / "restored", databases=True)
        )
        assert site_backup.query("im", "SELECT to_json(body) FROM messages") == "old message"
        assert site_backup.query("app", "SELECT version FROM _schema_version") == 48
        for db in site_backup.DATABASES:
            assert site_backup.query(
                db, "SELECT (to_regclass('moss_offline_upgrade_reports') IS NULL)::int"
            )
    (archive / "app.dump").write_bytes(b"corrupt")
    assert "app.dump" in cli("backup", out).stderr


def test_external_coordinated_upgrade_waits_for_backup(external, tmp_path, monkeypatch):
    import upgrade_database

    times = iter((1, 3602))
    with monkeypatch.context() as waiting:
        waiting.setattr(upgrade_database.time, "monotonic", lambda: next(times))
        with pytest.raises(ValueError, match="等待 DBA 确认超时"):
            upgrade_database.wait_for_dba("one", tmp_path)
    (tmp_path / "dba-confirmed").touch()
    upgrade_database.snapshot("office", "one", tmp_path, coordinated=True)


def test_external_dba_restores_both_databases_from_prompt(databases, tmp_path, monkeypatch, capsys):
    import upgrade_database
    import upgrade_sync

    monkeypatch.setenv("MOSSWORK_OFFLINE_PG_FINGERPRINT", "bound")
    monkeypatch.setenv("MOSSWORK_DYNAMIC_WORKERS", "1")
    for url, purpose in zip(databases[:2], ("business", "communication"), strict=True):
        with psycopg.connect(url) as conn:
            conn.execute("CREATE TABLE mosswork_offline_binding(fingerprint text, purpose text)")
            conn.execute("INSERT INTO mosswork_offline_binding VALUES ('bound', %s)", (purpose,))
            if purpose == "communication":
                conn.execute("INSERT INTO schema_migrations VALUES (16)")

    def advance(stage):
        assert (
            upgrade_sync.main(
                [
                    stage,
                    "--site",
                    "office",
                    "--batch",
                    "one",
                    "--bundle",
                    "a" * 64,
                    "--source",
                    "v0.0.19",
                    "--roles",
                    "control,web,communication,w",
                    "--workers",
                    "w",
                    "--pg-mode",
                    "customer",
                    "--timeout",
                    "0",
                ]
            )
            == 0
        )

    for stage in ("joined", "drained", "stopped", "files"):
        advance(stage)

    def dba_backup(_seconds):
        assert "所有主机已停写" in capsys.readouterr().out
        for i, url in enumerate(databases[:2]):
            subprocess.run(["pg_dump", "-w", "-Fc", "-f", tmp_path / str(i), "-d", url], check=True)
        (tmp_path / "dba-confirmed").touch()

    with monkeypatch.context() as waiting:
        waiting.setattr(upgrade_database.time, "sleep", dba_backup)
        upgrade_database.snapshot("office", "one", tmp_path, coordinated=True)
    for stage in ("backup", "database", "migrated"):
        advance(stage)
    with psycopg.connect(databases[1]) as conn:
        conn.execute("UPDATE messages SET body='new message'")
    with pytest.raises(ValueError, match="安全中止点"):
        advance("finish-rollback")
    for i, url in enumerate(databases[:2]):
        subprocess.run(
            [
                "pg_restore",
                "-w",
                "--clean",
                "--if-exists",
                "--single-transaction",
                "-d",
                url,
                tmp_path / str(i),
            ],
            check=True,
        )
    advance("finish-rollback")
    with psycopg.connect(databases[1]) as conn:
        assert conn.execute("SELECT body FROM messages").fetchone() == ("old message",)


@pytest.fixture
def external(databases, monkeypatch, tmp_path):
    for url, purpose in zip(databases[:2], ("business", "communication"), strict=True):
        with psycopg.connect(url) as conn:
            conn.execute("CREATE TABLE mosswork_offline_binding(fingerprint text, purpose text)")
            conn.execute("INSERT INTO mosswork_offline_binding VALUES ('bound', %s)", (purpose,))
    monkeypatch.setenv("MOSSWORK_OFFLINE_PG_FINGERPRINT", "bound")
    monkeypatch.setenv("PATH", str(tmp_path))
    return databases


def test_external_upgrade_never_invokes_pg_tools(external, tmp_path, monkeypatch):
    out = tmp_path / "out"
    result = cli("preflight", out)
    assert result.returncode == 0, result.stderr
    assert int(result.stdout) == 0
    result = cli("backup", out)
    assert result.returncode == 0, result.stderr
    assert "database dump skipped" in result.stdout and not out.exists()
    with monkeypatch.context() as readonly:
        readonly.setenv("PGOPTIONS", "-c default_transaction_read_only=on")
        assert "writable public schema" in cli("preflight", out).stderr
    with monkeypatch.context() as topology:
        topology.setenv("MOSSWORK_WORKER_URLS", '{"extra":"http://other"}')
        assert "Worker topology" in cli("preflight", out).stderr
    with psycopg.connect(external[0], autocommit=True) as conn:
        conn.execute("""INSERT INTO execution_runs(run_id,user_id,agent_id,thread_id,operation,
                     request_key,request_json,state,created_at,updated_at)
                     VALUES ('task-1',1,'one','thread','chat','key','{}','running',0,0)""")
        assert cli("preflight", out).returncode == 0
        assert "active" in cli("backup", out).stderr
        conn.execute("UPDATE execution_runs SET state='unknown'")
        assert "unknown runs" in cli("preflight", out).stderr
        conn.execute("UPDATE execution_runs SET state='completed'")
    for url in external[:2]:
        with psycopg.connect(url, autocommit=True) as conn:
            conn.execute("UPDATE mosswork_offline_binding SET fingerprint='wrong'")
            assert "another site" in cli("backup", out).stderr
            conn.execute("UPDATE mosswork_offline_binding SET fingerprint='bound'")
    assert not out.exists()


def test_external_s3_only_backup(external, tmp_path, monkeypatch):
    import upgrade_database

    out = tmp_path / "out"
    monkeypatch.setenv("MOSSWORK_SOURCE_S3_BUCKET", "bucket")
    asset = b"legacy"
    files = {hashlib.sha256(asset).hexdigest(): asset}
    manifest = json.dumps({"payload": {"size": len(asset), "sha256": next(iter(files))}}).encode()
    head = hashlib.sha256(manifest).hexdigest()
    files[head] = manifest
    with psycopg.connect(external[0]) as conn:
        conn.execute(
            "INSERT INTO resource_source_heads(user_id,manifest_sha256) VALUES (1,%s)", (head,)
        )

    class Storage:
        def get_object(self, *, Bucket, Key):
            assert Bucket == "bucket"
            body = files[Key.removeprefix("source/sha256/")]
            return {"ContentLength": len(body), "Body": io.BytesIO(body)}

    monkeypatch.setattr(SourceObjects, "client", Storage())
    upgrade_database.snapshot("office", "one", out)
    assert not (out / "databases").exists()
    plan = json.loads((out / "objects/plan.json").read_bytes())
    assert plan["scope"] == "upgrade-source-objects" and not plan["database_backup"]
    archive = out / "objects/source-objects.tar.gz"
    with tarfile.open(archive) as tar:
        assert {
            Path(item.name).name: tar.extractfile(item).read() for item in tar if item.isfile()
        } == files
    assert cli("backup", out).returncode == 0
    archive.write_bytes(b"damaged")
    assert "checksum" in cli("backup", out).stderr


@pytest.mark.skipif(os.name != "posix", reason="local PostgreSQL server with a Unix socket")
def test_legacy_bootstrap_sql(tmp_path, monkeypatch):
    # The original SQL creates cluster-wide roles and fixed database names.
    # Never run it on a shared test server.
    if os.geteuid() == 0 or not all(shutil.which(t) for t in ("pg_ctl", "initdb", "psql")):
        pytest.skip("requires local PostgreSQL server tools under a non-root account")
    monkeypatch.syspath_prepend(str(OFFLINE))
    import external_pg
    import upgrade_sync

    for key in (
        "MOSSWORK_OFFLINE_PG_FINGERPRINT",
        "MOSSWORK_SOURCE_S3_BUCKET",
        "MOSSWORK_WORKER_URLS",
        "MOSSWORK_DATABASE_URL_FILE",
        "MOSSWORK_IM_DATABASE_URL_FILE",
    ):
        monkeypatch.delenv(key, raising=False)
    authority = tmp_path / "authority.json"
    authority.write_text(json.dumps({"db": "a" * 64, "im_db": "b" * 64}))
    sql_file = tmp_path / "bootstrap.sql"
    external_pg.write_bootstrap(authority, sql_file)
    data = tmp_path / "data"
    subprocess.run(
        ["initdb", "-D", data, "-U", "dba", "-A", "trust", "--locale=C", "-E", "UTF8"], check=True
    )
    with tempfile.TemporaryDirectory(dir="/tmp") as socket:
        pg = ["pg_ctl", "-D", data, "-w"]
        subprocess.run(
            [*pg, "-l", tmp_path / "pg.log", "-o", f"-c listen_addresses='' -k {socket}", "start"],
            check=True,
        )
        try:
            subprocess.run(
                ["psql", "-X", "-h", socket, "-U", "dba", "-d", "postgres", "-f", sql_file],
                check=True,
            )
            business = f"postgresql://mosswork_app@localhost/mosswork?host={socket}"
            im = f"postgresql://im_app@localhost/mosswork_im?host={socket}"
            monkeypatch.setenv("MOSSWORK_DATABASE_URL", business)
            monkeypatch.setenv("MOSSWORK_IM_DATABASE_URL", im)
            with psycopg.connect(business) as conn:
                conn.execute("""CREATE TABLE offline_site(identity text);
                    INSERT INTO offline_site VALUES ('office');
                    CREATE TABLE _schema_version(version int);
                    INSERT INTO _schema_version VALUES (48);
                    CREATE TABLE execution_runs(run_id text,state text);
                    CREATE TABLE settings(key text,value text);
                    INSERT INTO settings VALUES ('execution.workers','{"w":"http://w"}');
                    CREATE TABLE execution_placements(node_id text,volume_name text,agent_id text)""")
            with psycopg.connect(im) as conn:
                conn.execute("""CREATE TABLE schema_migrations(version int);
                    INSERT INTO schema_migrations VALUES (16);
                    CREATE TABLE messages(body text)""")
            out = tmp_path / "out"
            sync_args = [
                "--site",
                "office",
                "--batch",
                "one",
                "--bundle",
                "a" * 64,
                "--source",
                "v0.0.19",
                "--roles",
                "control,communication,web,w",
                "--workers",
                "w",
                "--pg-mode",
                "issued",
                "--timeout",
                "0",
            ]
            with monkeypatch.context() as tools:
                tools.setenv("PATH", str(tmp_path))
                for command in ("preflight", "backup"):
                    result = cli(command, out)
                    assert result.returncode == 0, result.stderr
                assert not out.exists()
                assert upgrade_sync.main(["joined", *sync_args]) == 0
                with psycopg.connect(im, autocommit=True) as conn:
                    conn.execute("GRANT USAGE ON SCHEMA public TO PUBLIC")
                    assert "bootstrap.sql" in cli("backup", out).stderr
                    with pytest.raises(ValueError, match="bootstrap.sql"):
                        upgrade_sync.main(["drained", *sync_args])
                    conn.execute("REVOKE USAGE ON SCHEMA public FROM PUBLIC")
                    conn.execute("GRANT CONNECT ON DATABASE mosswork_im TO PUBLIC")
                    assert "bootstrap.sql" in cli("preflight", out).stderr
                    conn.execute("REVOKE CONNECT ON DATABASE mosswork_im FROM PUBLIC")
                assert upgrade_sync.main(["drained", *sync_args]) == 0
                with psycopg.connect(
                    dbname="postgres", host=socket, user="dba", autocommit=True
                ) as admin:
                    admin.execute("REVOKE CONNECT ON DATABASE postgres FROM PUBLIC")
                    assert "bootstrap.sql" in cli("backup", out).stderr
                    admin.execute("CREATE ROLE mosswork_bootstrap")
                assert "pg_dump" in cli("preflight", out).stderr
                assert upgrade_sync.main(["stopped", *sync_args]) == 75
        finally:
            subprocess.run([*pg, "-m", "fast", "stop"], check=True)


def test_legacy_s3_and_concurrent_writes(databases, tmp_path, monkeypatch):
    import site_backup
    import upgrade_database

    out = tmp_path / "out"
    asset = b"old skill"
    files = {hashlib.sha256(asset).hexdigest(): asset}
    manifest = json.dumps({"file": {"sha256": next(iter(files)), "size": len(asset)}}).encode()
    head = hashlib.sha256(manifest).hexdigest()
    files[head] = manifest
    with psycopg.connect(databases[0]) as conn:
        conn.execute(
            "INSERT INTO resource_source_heads(user_id,manifest_sha256) VALUES (1,%s)", (head,)
        )
    monkeypatch.setenv("MOSSWORK_SOURCE_S3_BUCKET", "legacy")

    class Storage:
        def get_object(self, *, Bucket, Key):
            body = files[Key.removeprefix("source/sha256/")]
            return {"ContentLength": len(body), "Body": io.BytesIO(body)}

    monkeypatch.setattr(SourceObjects, "client", Storage())
    export = upgrade_database.export_source_objects

    def changed(stage, plan):
        export(stage, plan)
        with psycopg.connect(databases[1]) as conn:
            conn.execute("INSERT INTO messages VALUES ('new message')")

    with monkeypatch.context() as race:
        race.setattr(upgrade_database, "export_source_objects", changed)
        with pytest.raises(ValueError, match="database changed"):
            upgrade_database.snapshot("office", "one", out)
    assert not list(out.iterdir())
    upgrade_database.snapshot("office", "one", out)
    archive = out / "databases"
    plan = json.loads((archive / "plan.json").read_bytes())
    target = tmp_path / "restored"
    site_backup.restore(plan, argparse.Namespace(input=archive, target=target, databases=False))
    assert {f.name: f.read_bytes() for f in (target / "source-objects").iterdir()} == files


def test_current_schema_requires_shared_objects(databases, tmp_path, monkeypatch):
    out = tmp_path / "out"
    for var, dsn in zip(
        ("MOSSWORK_DATABASE_URL", "MOSSWORK_IM_DATABASE_URL"), databases[:2], strict=True
    ):
        monkeypatch.delenv(var + "_FILE")
        monkeypatch.setenv(var, dsn)
    with closing(PostgresPool(databases[0])) as pool:
        migrate.run_migrations(pool)
    content = b"skill"
    digest = hashlib.sha256(content).hexdigest()
    file = {"sha256": digest, "size": len(content), "chunks": [digest]}
    with psycopg.connect(databases[0], autocommit=True) as conn:
        conn.execute(
            """INSERT INTO shared_resource_versions(version,kind,resource_id,manifest,created_at)
                        VALUES ('v1','skill_package','pkg',%s,1)""",
            (json.dumps({"SKILL.md": file}),),
        )
        result = cli("backup", out)
        assert result.returncode and "missing source object" in result.stderr
        assert not (out / "databases").exists()
        conn.execute("INSERT INTO source_objects(sha256,content) VALUES (%s,%s)", (digest, content))
        result = cli("backup", out)
        assert result.returncode == 0, result.stderr
