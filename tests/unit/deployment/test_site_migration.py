"""Real PostgreSQL coordination with separate Worker roots and no control service."""

from __future__ import annotations

import json
import os
import sys
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from octop.config import MossworkConfig
from octop.infra.db import migrate
from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import PostgresPool
from octop.infra.db.services import build_shared_services
from octop.infra.execution.roles import require_resources_migrated
from octop.infra.shared_resources import SharedResources
from octop.infra.utils.paths import PathLayout


@pytest.fixture
def cluster(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    admin_url = os.getenv("MOSSWORK_IM_TEST_DATABASE_URL")
    if not admin_url:
        pytest.skip("dedicated temporary PostgreSQL admin URL required")
    monkeypatch.syspath_prepend(
        str(Path(__file__).resolve().parents[3] / "docker/enterprise/offline")
    )
    monkeypatch.delenv("MOSSWORK_SOURCE_S3_BUCKET", raising=False)
    monkeypatch.setenv("MOSSWORK_WORKER_URLS", '{"a":"http://a","b":"http://b"}')
    from site_migration import Migration

    name = "moss_resource_test_" + uuid.uuid4().hex[:12]
    with psycopg.connect(admin_url, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    params = conninfo_to_dict(admin_url)
    params["dbname"] = name
    monkeypatch.delenv("MOSSWORK_DATABASE_URL_FILE", raising=False)
    monkeypatch.setenv(
        "MOSSWORK_DATABASE_URL",
        f"postgresql://localhost/{name}?"
        + urlencode({k: v for k, v in params.items() if k != "dbname"}),
    )
    db = PostgresPool(make_conninfo(**params))
    try:
        # Seed the catalog before creating the shared resource and index tables.
        with monkeypatch.context() as legacy:
            old = [item for item in migrate._discover(db.dialect) if item[0] <= 48]
            legacy.setattr(migrate, "_discover", lambda dialect: old)
            run_migrations(db)
            assert migrate._current_version(db) == 48

        def node(node_id: str) -> Any:
            services = build_shared_services(
                db=db, paths=PathLayout(tmp_path / node_id), config=MossworkConfig()
            )
            return Migration(services, "office", "a" * 64)

        site = node("control").s
        site.execution_repo.configure_topology({"a": "http://a", "b": "http://b"})
        with db.transaction() as conn:
            conn.execute("CREATE TABLE offline_site (identity TEXT)")
            conn.execute("INSERT INTO offline_site VALUES ('office')")
            for worker in ("a", "b"):
                conn.execute(
                    "INSERT INTO execution_nodes(node_id,incarnation,role,state,lease_until,updated_at) "
                    "VALUES(?,'boot','worker','stopped',0,0)",
                    (worker,),
                )
                conn.execute("INSERT INTO execution_stops VALUES(?,'boot','proof',0)", (worker,))
        site.skill_package_repo.create(id="pkg", name="P", created_by="admin", skill_count=0)
        site.published_expert_repo.create(id="ex", slug="demo", name="Demo", created_by="admin")
        (node("a").s.paths.skill_packages_dir / "pkg/skills").mkdir(parents=True)
        expert = node("b").s.paths.published_experts_dir / "ex"
        expert.mkdir(parents=True)
        (expert / "manifest.json").write_text(json.dumps({"id": "demo"}))
        user = site.user_repo.create(username="owner", role="admin")
        kb = site.knowledge_repo.create_base(owner_user_id=user, name="docs")
        doc = site.knowledge_repo.create_document(
            kb_id=kb.id, filename="old.txt", content_type="text/plain", status="ready", byte_size=3
        )
        original = node("a").s.paths.knowledge_dir / kb.id / "docs" / f"{doc.id}.txt"
        original.parent.mkdir(parents=True)
        original.write_bytes(b"old")
        legacy_control = node("control")
        legacy_control.begin("v0.0.19", "snapshot", prepare=True)
        assert legacy_control.status() == {"state": "absent"}
        with pytest.raises(ValueError, match="upgrade the database schema"):
            legacy_control.begin("v0.0.19", "snapshot")
        run_migrations(db)
        assert migrate._current_version(db) >= 51
        yield node("control"), node("a"), node("b"), original
    finally:
        db.close()
        with psycopg.connect(admin_url, autocommit=True) as admin:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


def test_site_migration_command(cluster: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    import site_migration

    control, a, b, _ = cluster

    def command(
        action: str, host: Any, node: str = "", backup: str = "snapshot", source: str = "v0.0.19"
    ) -> int:
        monkeypatch.setenv("MOSSWORK_HOME", str(host.s.paths.root))
        monkeypatch.setenv("MOSSWORK_NODE_ID", node)
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "site_migration.py",
                action,
                "--site",
                "office",
                "--bundle",
                "a" * 64,
                "--timeout",
                "0",
                "--source",
                source,
                "--backup-id",
                backup,
            ],
        )
        return site_migration.main()

    assert command("check", control) == 75
    assert command("prepare", control) == 0
    assert command("begin", control) == 0
    with pytest.raises(ValueError, match="wrong backup ID"):
        command("worker", a, "a", backup="typo")
    with pytest.raises(ValueError, match="wrong source version"):
        command("worker", a, "a", source="v0.0.18")
    assert control.status()["waiting_for"] == ["a", "b"]
    for _ in range(2):
        assert command("worker", a, "a") == 75
        assert command("worker", b, "b") == 75
        assert command("control", control) == 75
    assert command("ready", control) == 0
    assert command("health", control) == 75
    assert command("check", b) == 0
    assert not a.s.paths.config.exists() and not b.s.paths.config.exists()
    with control.db.transaction() as conn:
        conn.execute("UPDATE execution_nodes SET state='ready'")
    assert command("prepare", control) == command("begin", control) == 0
    with pytest.raises(ValueError, match="resume"):
        command("prepare", control, backup="other")
    monkeypatch.setenv("MOSSWORK_WORKER_URLS", '{"a":"http://a"}')
    with pytest.raises(ValueError, match="topology"):
        command("prepare", control)


def test_empty_site_and_wrong_schema(cluster: Any) -> None:
    control, a, b, _ = cluster
    with control.db.transaction() as conn:
        conn.execute("DELETE FROM knowledge_documents")
        conn.execute("DELETE FROM published_experts")
        conn.execute("DELETE FROM skill_packages")
    control.begin("v0.0.19", "snapshot")
    for _ in range(2):
        a.run("a", 0)
        b.run("b", 0)
        control.run(None, 0)
    assert control.status()["state"] == "complete"
    assert control.status()["verified"] == 0
    for value in (0, 47, 999):
        with control.db.transaction() as conn:
            conn.execute("UPDATE _schema_version SET version=?", (value,))
        with pytest.raises(ValueError, match="unsupported source database"):
            type(control)(control.s, control.site, control.bundle)


def test_automatic_site_migration_and_resume(cluster: Any) -> None:
    control, a, b, original = cluster
    s = control.s
    with pytest.raises(ValueError, match="Unmigrated"):
        require_resources_migrated(s.db)
    assert a.run("a", 0) == 75
    control.begin("v0.0.19")
    assert a.run("a", 0) == 75
    assert control.status()["waiting_for"] == ["b"]
    assert control.run(None, 0) == 75
    control.begin("v0.0.19")
    assert control.status()["waiting_for"] == ["b"]
    assert b.run("b", 0) == 75
    assert control.run(None, 0) == 75
    assert a.run("a", 0) == 75
    assert not SharedResources(s).has_history("skill_package", "pkg")
    assert b.run("b", 0) == 75
    with pytest.raises(ValueError, match="Incomplete"):
        require_resources_migrated(s.db)
    control.control(control.status())
    assert control.status()["verified"] == 3
    assert control.run(None, 0) == 0
    assert a.run("a", 0) == 0
    assert b.run("b", 0) == 0
    assert (SharedResources(b.s).resolve_tree("skill_package", "pkg") / "skills").is_dir()
    assert (SharedResources(a.s).resolve_tree("published_expert", "ex") / "manifest.json").is_file()
    assert original.read_bytes() == b"old"
    assert s.knowledge_repo.pending_index_jobs() == [(original.parents[1].name, original.stem)]
    version = SharedResources(s).version("skill_package", "pkg")
    control.begin("v0.0.19")
    assert control.run(None, 0) == 0
    assert SharedResources(s).version("skill_package", "pkg") == version


def test_site_migration_refuses_conflicts_and_quota(cluster: Any) -> None:
    control, a, b, original = cluster
    other = b.s.paths.skill_packages_dir / "pkg/skills"
    other.mkdir(parents=True)
    extra = other / "different"
    extra.write_bytes(b"x")
    control.begin("v0.0.19")
    a.run("a", 0)
    b.run("b", 0)
    with pytest.raises(ValueError, match="conflict"):
        control.run(None, 0)
    assert control.status()["state"] == "failed"
    assert not SharedResources(a.s).has_history("skill_package", "pkg")
    extra.unlink()
    a.s.settings_repo.set("source_objects.max_bytes", "1")
    control.begin("v0.0.19")
    a.run("a", 0)
    b.run("b", 0)
    with pytest.raises(ValueError, match="quota short"):
        control.run(None, 0)
    assert not SharedResources(a.s).has_history("skill_package", "pkg")
    a.s.settings_repo.set("source_objects.max_bytes", "100000")
    control.begin("v0.0.19")
    a.run("a", 0)
    b.run("b", 0)
    control.run(None, 0)
    original.write_bytes(b"new")
    with pytest.raises(ValueError, match="changed since scan"):
        a.run("a", 0)
    assert not SharedResources(a.s).has_history("skill_package", "pkg")


def test_refuse_bad_identity_and_missing_stop_proof(cluster: Any) -> None:
    control, a, b, original = cluster
    with a.db.transaction() as conn:
        conn.execute("UPDATE execution_nodes SET state='ready' WHERE node_id='b'")
    with pytest.raises(ValueError, match="missing Worker stop proof"):
        control.begin("v0.0.19")
    with a.db.transaction() as conn:
        conn.execute("UPDATE execution_nodes SET state='stopped' WHERE node_id='b'")
    control.begin("v0.0.19")
    with pytest.raises(ValueError, match="resume"):
        control.begin("different")
    a.bundle = "b" * 64
    with pytest.raises(ValueError, match="differs"):
        a.run("a", 0)
    control.site = "other"
    with pytest.raises(ValueError, match="wrong site"):
        control.begin("v0.0.19")


def test_no_publish_with_missing_shared_object(cluster: Any) -> None:
    control, a, b, original = cluster
    control.begin("v0.0.19")
    for _ in range(2):
        a.run("a", 0)
        b.run("b", 0)
        if control.status()["state"] == "scan":
            control.run(None, 0)
    with a.db.transaction() as conn:
        conn.execute("DELETE FROM source_objects")
    with pytest.raises(OSError, match="unavailable"):
        control.run(None, 0)
    assert not SharedResources(a.s).has_history("skill_package", "pkg")
    assert original.read_bytes() == b"old"


def test_health_waits_for_active_workers_and_indexes(
    cluster: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    control, a, b, original = cluster
    control.begin("v0.0.19", "snapshot")
    with pytest.raises(ValueError, match="resume"):
        control.begin("v0.0.19", "other")
    for _ in range(2):
        a.run("a", 0)
        b.run("b", 0)
        control.run(None, 0)
    assert control.health() == 75
    with a.db.transaction() as conn:
        conn.execute(
            "UPDATE execution_nodes SET state='ready',lease_until=EXTRACT(EPOCH FROM clock_timestamp())::bigint+60 WHERE node_id='a'"
        )
    monkeypatch.setenv("MOSSWORK_REVOKED_WORKERS", '["b"]')
    assert control.health() == 75
    repo = a.s.knowledge_repo
    claim = repo.claim_index(original.parents[1].name, original.stem, lease_seconds=60)
    assert claim and repo.finish_index(
        claim, chunks=[("old", b"\0" * 4)], profile="v1", model="test", dimension=1
    )
    assert control.health() == 0
    monkeypatch.delenv("MOSSWORK_REVOKED_WORKERS")
    assert control.health() == 75
    with a.db.transaction() as conn:
        conn.execute("DELETE FROM knowledge_document_chunks")
    monkeypatch.setenv("MOSSWORK_REVOKED_WORKERS", '["b"]')
    assert control.health() == 75
