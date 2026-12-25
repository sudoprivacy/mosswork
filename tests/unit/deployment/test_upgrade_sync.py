"""Multi-host barriers across distinct PostgreSQL business and IM databases."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext
from pathlib import Path
from typing import Any

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo


@pytest.fixture
def sync(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.syspath_prepend(
        str(Path(__file__).resolve().parents[3] / "docker/enterprise/offline")
    )
    import upgrade_sync

    monkeypatch.setattr(upgrade_sync, "POLL", 0.02)
    for key in (
        "MOSSWORK_DATABASE_URL",
        "MOSSWORK_IM_DATABASE_URL",
        "MOSSWORK_OFFLINE_PG_FINGERPRINT",
    ):
        monkeypatch.delenv(key, raising=False)
        monkeypatch.delenv(key + "_FILE", raising=False)
    return upgrade_sync


@pytest.fixture
def pair(sync: Any, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[tuple[str, str]]:
    admin_url = os.getenv("MOSSWORK_IM_TEST_DATABASE_URL")
    if not admin_url:
        pytest.skip("dedicated temporary PostgreSQL admin URL required")
    names = []
    urls = []
    try:
        for purpose in ("business", "im"):
            name = f"moss_upgrade_{purpose}_{uuid.uuid4().hex[:12]}"
            with psycopg.connect(admin_url, autocommit=True) as admin:
                admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
            names.append(name)
            params = conninfo_to_dict(admin_url)
            params["dbname"] = name
            urls.append(make_conninfo(**params))
        with psycopg.connect(urls[0]) as business:
            business.execute("CREATE TABLE offline_site (identity TEXT)")
            business.execute("INSERT INTO offline_site VALUES ('office')")
            business.execute("CREATE TABLE settings (key TEXT,value TEXT)")
            business.execute("""INSERT INTO settings VALUES
                ('execution.workers','{"worker-a":"http://a","worker-b":"http://b"}')""")
        with psycopg.connect(urls[1]) as im:
            im.execute("CREATE TABLE schema_migrations(version bigint)")
            im.execute("INSERT INTO schema_migrations VALUES (16)")
        monkeypatch.setenv("MOSSWORK_DATABASE_URL", urls[0])
        path = tmp_path / "im.txt"
        path.write_text(urls[1])
        monkeypatch.setenv("MOSSWORK_IM_DATABASE_URL_FILE", str(path))
        yield urls[0], urls[1]
    finally:
        with psycopg.connect(admin_url, autocommit=True) as admin:
            for name in names:
                admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


def args(stage: str, roles: str, **settings: str) -> list[str]:
    options = {
        "site": "office",
        "batch": "night-1",
        "bundle": "a" * 64,
        "source": "v0.0.19",
        "roles": roles,
        "workers": "worker-a,worker-b",
        "pg-mode": "issued",
        "timeout": "0",
        **settings,
    }
    return [stage, *(part for key, value in options.items() for part in ["--" + key, value])]


def test_edge_and_invalid_roles(sync: Any) -> None:
    assert sync.main(args("joined", "edge")) == 0
    assert sync.main(args("joined", "edge", workers="")) == 0
    with pytest.raises(ValueError, match="unexpected role"):
        sync.main(args("joined", "pg", **{"pg-mode": "customer"}))


def test_stop_waiting_before_drain(sync, pair, monkeypatch, tmp_path):
    from upgrade_database import EXCLUDE

    monkeypatch.setenv("MOSSWORK_DYNAMIC_WORKERS", "1")
    with psycopg.connect(pair[0]) as conn:
        conn.execute("CREATE TABLE execution_control(id INTEGER PRIMARY KEY)")
        conn.execute("INSERT INTO execution_control VALUES(1)")
        conn.execute("CREATE UNIQUE INDEX setting_key ON settings(key)")
    assert sync.main(args("joined", "control")) == 75
    with pytest.raises(ValueError, match="Control"):
        sync.main(args("abort", "worker-a"))
    with pytest.raises(ValueError, match="另一个"):
        sync.main(args("abort", "control", batch="wrong"))
    assert sync.main(args("abort", "control")) == 0
    assert sync.main(args("abort", "worker-a")) == 0
    with pytest.raises(ValueError, match="已中止"):
        sync.main(args("joined", "worker-a"))
    with psycopg.connect(pair[0]) as conn:
        assert not conn.execute(
            "SELECT 1 FROM settings WHERE key='execution.upgrade_batch'"
        ).fetchone()
    roles = "control,communication,web,pg,worker-a,worker-b"
    assert sync.main(args("joined", "control", batch="night-2")) == 75
    assert sync.main(args("abort", "worker-a")) == 0
    assert sync.main(args("abort", "communication", workers="", **{"pg-mode": "coordinated"})) == 0
    with pytest.raises(ValueError, match="不匹配"):
        sync.main(args("abort", "worker-a", bundle="b" * 64))
    with pytest.raises(ValueError, match="另一个"):
        sync.main(args("abort", "control"))
    with psycopg.connect(pair[0]) as conn:
        assert conn.execute(
            "SELECT value FROM settings WHERE key='execution.upgrade_batch'"
        ).fetchone() == ("night-2",)
    for stage in sync.STAGES[:6]:
        assert sync.main(args(stage, roles, batch="night-2")) == 0
        if stage in ("joined", "drained", "stopped"):
            for action in ("abort", "finish-rollback"):
                with pytest.raises(ValueError, match="安全中止点"):
                    sync.main(args(action, roles, batch="night-2"))
            with psycopg.connect(pair[0]) as conn:
                assert conn.execute(
                    "SELECT value FROM settings WHERE key='execution.upgrade_batch'"
                ).fetchone() == ("night-2",)
        if stage == "files":
            for index, url in enumerate(pair):
                subprocess.run(
                    ["pg_dump", "-w", EXCLUDE, "-Fc", "-f", tmp_path / str(index), "-d", url],
                    check=True,
                )
    for action in ("abort", "finish-rollback"):
        with pytest.raises(ValueError, match="安全中止点"):
            sync.main(args(action, roles, batch="night-2"))
    for index, url in enumerate(pair):
        subprocess.run(
            [
                "pg_restore",
                "-w",
                "--clean",
                "--if-exists",
                "--exit-on-error",
                "-d",
                url,
                tmp_path / str(index),
            ],
            check=True,
        )
        if index == 0:
            with pytest.raises(ValueError, match="安全中止点"):
                sync.main(args("finish-rollback", "control", batch="night-2"))
            with psycopg.connect(url) as conn:
                assert conn.execute(
                    "SELECT value FROM settings WHERE key='execution.upgrade_batch'"
                ).fetchone() == ("night-2",)
    with monkeypatch.context() as legacy:
        legacy.setenv("MOSS_CONVERT_SITE", "1")
        with psycopg.connect(pair[0]) as conn:
            conn.execute("INSERT INTO settings VALUES('execution.dynamic_site','office')")
        with pytest.raises(ValueError, match="转换后的 Worker"):
            sync.main(args("finish-rollback", "control", batch="night-2"))
        with psycopg.connect(pair[0]) as conn:
            conn.execute("DELETE FROM settings WHERE key='execution.dynamic_site'")
    assert sync.main(args("finish-rollback", "control", batch="night-2")) == 0
    assert sync.main(args("finish-rollback", "control", batch="night-2")) == 0
    assert sync.main(args("joined", roles, batch="night-3")) == 0
    assert sync.main(args("finish-rollback", "worker-a", batch="night-2")) == 0


def test_rollback_needs_both_batch_records(sync, pair):
    with psycopg.connect(pair[0]) as conn:
        conn.execute("CREATE TABLE execution_control(id INTEGER PRIMARY KEY)")
    with pytest.raises(ValueError, match="缺少原批次"):
        sync.main(args("finish-rollback", "control"))


def test_authentication_failure_does_not_poll(sync, monkeypatch):
    def reject(*args, **kwargs):
        raise psycopg.OperationalError("password authentication failed for user")

    monkeypatch.setattr(psycopg, "connect", reject)
    monkeypatch.setenv("MOSSWORK_DATABASE_URL", "ignored")
    with pytest.raises(ValueError, match="认证失败"):
        sync.main(args("joined", "control"))


def test_retry_pg_recreation(sync, monkeypatch):
    import upgrade_host

    attempts = iter((False, True))

    def read():
        if not next(attempts):
            raise psycopg.OperationalError()
        return "ready"

    monkeypatch.setattr(upgrade_host.time, "sleep", lambda *_: None)
    assert upgrade_host.retry_postgres(read) == "ready"
    with pytest.raises(ValueError, match="unexpected"):
        upgrade_host.retry_postgres(lambda: int("unexpected"))


def test_postgres_legacy_enrollment_retry(sync, pair, monkeypatch, tmp_path):
    import upgrade_host
    from upgrade_host import adopt_workers, upgrade_capacity

    from octop.infra.db.migrate import run_migrations
    from octop.infra.db.pool import PostgresPool
    from octop.infra.db.repos.execution import ExecutionRepo
    from octop.infra.execution.enrollment import authorized_worker

    monkeypatch.setenv("MOSSWORK_DYNAMIC_WORKERS", "1")
    settings = {
        "SITE_ID": "office",
        "PG_MODE": "issued",
        "REVOKED_WORKERS": [],
        "WORKERS": {
            "legacy": {
                "ip": "10.2.3.4",
                "port": 9001,
                "sandbox_slots": 3,
                "tasks_per_sandbox": 1,
                "sandbox_memory": "256m",
            }
        },
    }
    token = "a" * 40
    registry = {"legacy": hashlib.sha256(token.encode()).hexdigest()}
    with psycopg.connect(pair[0]) as conn:
        conn.execute("DROP TABLE settings")
    with closing(PostgresPool(pair[0])) as pool:
        run_migrations(pool)
        repo = ExecutionRepo(pool)
        repo.configure_topology({"legacy": "http://10.2.3.4:9001"})
        with psycopg.connect(pair[0]) as conn:
            conn.read_only = True
            adopt_workers(conn, settings, registry, "retry", check_only=True)
            with pytest.raises(ValueError, match="授权清单"):
                adopt_workers(conn, settings, {}, "retry", check_only=True)
        with psycopg.connect(pair[0]) as conn:
            conn.execute(
                "INSERT INTO settings(key,value) VALUES('execution.upgrade_batch','retry')"
            )
            with pytest.raises(ValueError, match="批次"):
                adopt_workers(conn, settings, registry, "wrong")
            adopt_workers(conn, settings, registry, "retry")
            adopt_workers(conn, settings, registry, "retry")
        repo.initialize_dynamic_workers("office")
        assert authorized_worker(repo, "legacy", "Bearer " + token)
        assert not authorized_worker(repo, "legacy", "Bearer " + "b" * 40)
        repo.register(
            "legacy",
            "new-generation",
            "worker",
            container_id="new-container",
            capacity=3,
            sandbox_slots=3,
            dynamic=True,
        )
        assert any(
            row["node_id"] == "legacy" and row["state"] == "draining" for row in repo.nodes()
        )
        repo.heartbeat("legacy", "new-generation")
        assert any(row["node_id"] == "legacy" and row["state"] == "ready" for row in repo.nodes())

        # An upgrade must not reinterpret a generated old limit as an operator override.
        monkeypatch.setattr(upgrade_host, "atomic", lambda path, data: path.write_bytes(data))
        settings["DYNAMIC_WORKERS"] = "1"
        settings["WORKERS"]["legacy"]["id"] = "legacy"
        operator = tmp_path / "site.env"
        operator.write_text("WORKER_ID=legacy\n")
        installed = tmp_path / "installed.env"
        installed.write_text("SITE_ID=office\n")
        args = ("retry", settings, ["legacy"], operator, installed, tmp_path)
        with psycopg.connect(pair[0]) as conn, pytest.raises(ValueError, match="停止证明"):
            upgrade_capacity(conn, *args)
        repo.drain("legacy", "new-generation")
        repo.record_stop(
            "legacy",
            "new-generation",
            {"container_id": "new-container", "running": False, "finished_at": "done"},
        )
        with psycopg.connect(pair[0]) as conn:
            upgrade_capacity(conn, *args)
        assert '"sandbox_slots":30' in (tmp_path / "env").read_text()
        repo.register(
            "legacy",
            "after-upgrade",
            "worker",
            container_id="replacement",
            capacity=30,
            sandbox_slots=30,
            dynamic=True,
        )
        repo.heartbeat("legacy", "after-upgrade")
        assert repo.sandbox_budget()["limit_bytes"] == 30 * 256 * 1024**2


@pytest.mark.parametrize("binding", [None, "original-site-fingerprint"])
def test_legacy_control_adopts_workers_once(sync, tmp_path, binding, monkeypatch):
    from upgrade_host import (
        adopt_workers,
        check_worker_generations,
        local_topology,
        revoked_workers,
    )

    from octop.infra.db.migrate import run_migrations
    from octop.infra.db.pool import SqlitePool
    from octop.infra.db.repos.execution import ExecutionConflict, ExecutionRepo

    settings = {
        "SITE_ID": "office",
        "PG_MODE": "customer" if binding else "issued",
        "REVOKED_WORKERS": ["old-b"],
        "WORKERS": {
            key: {
                "ip": "10.2.3.4",
                "port": port,
                "sandbox_slots": 3,
                "tasks_per_sandbox": 1,
                "sandbox_memory": "256m",
            }
            for key, port in (("old-a", 9001), ("old-b", 9002))
        },
    }
    topology = {"old-a": "http://10.2.3.4:9001", "old-b": "http://10.2.3.4:9002"}
    db = SqlitePool(tmp_path / "site.db")
    try:
        run_migrations(db)
        repo = ExecutionRepo(db)
        repo.configure_topology(topology)
        with db.transaction() as conn:
            # Only adapt the PostgreSQL table lookup and placeholder syntax.
            class Connection:
                def execute(self, sql, params=()):
                    if "to_regclass" in sql:
                        return conn.execute("SELECT ?", (binding,))
                    if "FROM public.offline_site" in sql:
                        return self
                    if "execution.dynamic_site" in sql and sql.startswith("SELECT value "):
                        return self
                    return conn.execute(sql.replace("%s", "?").replace("public.", ""), params)

                def fetchone(self):
                    return ("office",)

                def fetchall(self):
                    return [("office",)]

            if binding:
                conn.execute("CREATE TABLE mosswork_offline_binding(fingerprint TEXT,purpose TEXT)")
                conn.execute(
                    "INSERT INTO mosswork_offline_binding VALUES(?,'business')", (binding,)
                )
            with pytest.raises(ValueError, match="授权摘要"):
                adopt_workers(Connection(), settings, {"old-a": ""}, "batch1")
            with pytest.raises(ValueError, match="授权清单"):
                adopt_workers(Connection(), settings, {"old-b": "b" * 64}, "batch1")
            for _ in range(2):
                adopt_workers(Connection(), settings, {"old-a": "a" * 64}, "batch1")
            assert revoked_workers(Connection(), topology) == ["old-b"]
            with pytest.raises(ValueError, match="缺少登记信息"):
                revoked_workers(Connection(), ["missing"])
            check_worker_generations(Connection(), {})
            with pytest.raises(ValueError, match="old-a, old-b"):
                check_worker_generations(Connection(), topology)
            with pytest.raises(ValueError, match="转换批次"):
                adopt_workers(Connection(), settings, {"old-a": "a" * 64}, "batch2")
            owner = conn.execute(
                "SELECT value FROM settings WHERE key='execution.legacy_upgrade'"
            ).fetchone()
            assert json.loads(owner[0]) == {"site": "office", "business_binding": binding}
        repo.initialize_dynamic_workers("office")
        assert repo.topology() == topology
        assert repo.accepts_worker("old-a", "a" * 64)
        assert not repo.accepts_worker("old-b", "b" * 64)
        with pytest.raises(ExecutionConflict, match="worker_upgrade_in_progress"):
            repo.issue_join_code("office", "c" * 64)
        with db.transaction() as conn:
            conn.execute("DELETE FROM settings WHERE key='execution.upgrade_batch'")
        assert repo.issue_join_code("office", "c" * 64) > 0
        with db.transaction() as conn:
            topology["new-c"] = "http://10.2.3.5:9003"
            conn.execute(
                "UPDATE settings SET value=? WHERE key='execution.workers'",
                (json.dumps(topology),),
            )
            monkeypatch.setattr(psycopg, "connect", lambda *a, **kw: nullcontext(Connection()))
            monkeypatch.setenv("MOSSWORK_DATABASE_URL", "business")
            monkeypatch.setenv("MOSSWORK_OFFLINE_PG_FINGERPRINT", "new-local-fingerprint")
            monkeypatch.setenv("MOSSWORK_DYNAMIC_WORKERS", "")
            monkeypatch.setenv("MOSSWORK_LOCAL_SITE", "")
            local = {"SITE_ID": "office", "LOCAL_CONFIG": "1"}
            assert local_topology(local, ["new-c"]) == (topology, settings["PG_MODE"])
            assert os.getenv("MOSSWORK_OFFLINE_PG_FINGERPRINT") == binding
            conn.execute("UPDATE settings SET value='{}' WHERE key='execution.legacy_upgrade'")
            with pytest.raises(ValueError, match="绑定"):
                local_topology(local, ["new-c"])
    finally:
        db.close()


def test_dynamic_empty_membership_and_communication_peer(
    sync: Any, pair: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MOSSWORK_LOCAL_SITE", "office")
    monkeypatch.setenv("MOSSWORK_DYNAMIC_WORKERS", "1")
    with psycopg.connect(pair[0]) as conn:
        conn.execute("CREATE TABLE execution_control(id INTEGER PRIMARY KEY)")
        conn.execute("INSERT INTO execution_control VALUES(1)")
        conn.execute("CREATE UNIQUE INDEX setting_key ON settings(key)")
        conn.execute("UPDATE settings SET value='{}' WHERE key='execution.workers'")
    for stage in sync.STAGES:
        control = args(stage, "control,web", workers="", **{"pg-mode": "customer"})
        communication = args(stage, "communication", workers="", **{"pg-mode": "coordinated"})
        assert sync.main(control) == 75
        assert sync.main(communication) == 75
        assert sync.main(control) == 0
        assert sync.main(communication) == 0
        with psycopg.connect(pair[0]) as conn:
            row = conn.execute(
                "SELECT value FROM settings WHERE key='execution.upgrade_batch'"
            ).fetchone()
            assert row == (None if stage == "published" else ("night-1",))


def test_simultaneous_hosts_and_resume(sync: Any, pair: tuple[str, str]) -> None:
    hosts = ["pg,communication,web,edge", "worker-a,worker-b", "control"]
    assert sync.main(args("joined", "worker-a")) == 75
    assert sync.main(args("joined", "control")) == 75
    assert sync.main(args("joined", hosts[0])) == 75
    assert sync.main(args("joined", "worker-a")) == 75
    assert sync.main(args("joined", "control")) == 75
    with ThreadPoolExecutor(max_workers=3) as pool:
        for stage in sync.STAGES:
            futures = [pool.submit(sync.main, args(stage, host, timeout="10")) for host in hosts]
            assert [future.result() for future in futures] == [0, 0, 0]
            assert sync.main(args(stage, "control")) == 0
            if stage == "healthy":
                with pytest.raises(ValueError, match="另一个升级批次"):
                    sync.main(args("joined", "control", batch="night-2"))
    assert sync.main(args("joined", "control", batch="night-2", source="v0.0.20")) == 75
    with pytest.raises(ValueError, match="另一个升级批次"):
        sync.main(args("published", "worker-a"))


def test_issued_requires_proof_to_omit_pg(
    sync: Any, pair: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    roles = "web,communication,worker-a,worker-b"
    assert sync.main(args("joined", "control")) == 75
    assert sync.main(args("joined", roles)) == 75
    assert sync.main(args("joined", "control")) == 75
    monkeypatch.setattr(sync, "legacy_external_pg", lambda app, im: True)
    assert sync.main(args("joined", "control")) == 0
    assert sync.main(args("joined", roles)) == 0
    with psycopg.connect(pair[0]) as conn:
        assert conn.execute("SELECT spec->>'mode' FROM moss_offline_upgrade_sync").fetchone() == (
            "issued",
        )
    assert sync.main(args("drained", "pg")) == 75
    with pytest.raises(ValueError, match="unexpected managed pg"):
        sync.main(args("drained", "control"))


def test_mixed_batch_and_permissions(
    sync: Any, pair: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(ValueError, match="wrong business"):
        sync.main(args("joined", "control", site="other"))
    with pytest.raises(ValueError, match="topology"):
        sync.main(args("joined", "control", workers="worker-a"))
    assert sync.main(args("joined", "control")) == 75
    with pytest.raises(ValueError, match="previous upgrade"):
        sync.main(args("drained", "worker-a"))
    with pytest.raises(ValueError, match="mismatch"):
        sync.main(args("joined", "worker-a", source="v0.0.18"))
    with pytest.raises(ValueError, match="mismatch"):
        sync.main(args("joined", "communication", bundle="b" * 64))
    with pytest.raises(ValueError, match="先在 Control 中止"):
        sync.main(args("joined", "communication", batch="other"))
    with monkeypatch.context() as im:
        im.delenv("MOSSWORK_DATABASE_URL")
        assert sync.main(args("joined", "communication")) == 75
    with monkeypatch.context() as business:
        business.delenv("MOSSWORK_IM_DATABASE_URL_FILE")
        assert sync.main(args("joined", "pg,web,worker-a,worker-b")) == 75
    assert sync.main(args("joined", "control")) == 0


def test_customer_pg_and_reconnect(
    sync: Any, pair: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    real = psycopg.connect
    attempts = 0

    def connect(*pos: Any, **kwargs: Any) -> Any:
        nonlocal attempts
        attempts += 1
        if attempts == 2:
            raise psycopg.OperationalError("disconnect")
        return real(*pos, **kwargs)

    monkeypatch.setattr(psycopg, "connect", connect)
    roles = "control,communication,web,worker-a,worker-b"
    assert sync.main(args("joined", roles, timeout="5", **{"pg-mode": "customer"})) == 0
    assert attempts == 4
