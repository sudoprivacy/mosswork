"""Offline resource migration uses complete, reviewed, node-local snapshots."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

import pytest

from octop.config import load_config
from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import SqlitePool
from octop.infra.db.services import SharedServices, build_shared_services
from octop.infra.knowledge.files import write_document
from octop.infra.shared_resources import SharedResources
from octop.infra.utils.paths import PathLayout


@pytest.fixture
def migration() -> Any:
    script = Path(__file__).resolve().parents[2] / "docker/enterprise/offline/migrate_resources.py"
    spec = importlib.util.spec_from_file_location("migrate_resources", script)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def workers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[SharedServices, SharedServices]:
    monkeypatch.setenv("MOSSWORK_HOME", str(tmp_path / "a"))
    db = SqlitePool(tmp_path / "site.db")
    run_migrations(db)

    def node(name: str) -> SharedServices:
        paths = PathLayout(tmp_path / name)
        return build_shared_services(db=db, paths=paths, config=load_config(paths.config))

    a, b = node("a"), node("b")
    a.execution_repo.configure_topology({"a": "http://a", "b": "http://b"})
    a.skill_package_repo.create(id="pack", name="P", created_by="admin", skill_count=1)
    a.published_expert_repo.create(id="expert", slug="demo", name="Demo", created_by="admin")
    for worker in (a, b):
        skill = worker.paths.skill_packages_dir / "pack/skills/tool"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_bytes(b"demo")
    return a, b


def test_complete_snapshot_conflicts_and_changed_files(migration: Any, workers: Any) -> None:
    a, b = workers
    path = b.paths.skill_packages_dir / "pack/skills/tool/info.txt"
    path.write_bytes(b"different")
    left, right = migration.scan(a, "a"), migration.scan(b, "b")
    with pytest.raises(ValueError, match="exactly one"):
        migration.plan([left])
    report = migration.plan([left, right])
    assert report["items"]["published_expert:expert"]["state"] == "missing"
    assert report["items"]["skill_package:pack"]["state"] == "conflict"
    assert migration.apply(a, "a", report, migration.digest(report)) == {}
    path.unlink()
    report = migration.plan([left, migration.scan(b, "b")])
    assert report["unique_chunk_bytes"] == 4
    with pytest.raises(ValueError, match="digest"):
        migration.apply(a, "a", report, "invalid")
    (a.paths.skill_packages_dir / "pack/skills/tool/info.txt").write_bytes(b"changed")
    with pytest.raises(ValueError, match="local data changed"):
        migration.apply(a, "a", report, migration.digest(report))
    assert not SharedResources(a).has_history("skill_package", "pack")


def test_empty_skill_package_requires_original_skills_directory(
    migration: Any, workers: Any
) -> None:
    a, b = workers
    a.skill_package_repo.create(id="empty", name="Empty", created_by="admin", skill_count=0)

    def state() -> str:
        report = migration.plan([migration.scan(a, "a"), migration.scan(b, "b")])
        return str(report["items"]["skill_package:empty"]["state"])

    assert state() == "missing"
    root = a.paths.skill_packages_dir / "empty"
    root.mkdir()
    assert state() == "conflict"
    (root / "skills").mkdir()
    assert state() == "ready"


def test_import_includes_verified_sources_and_is_idempotent(migration: Any, workers: Any) -> None:
    a, b = workers
    path = b.paths.published_experts_dir / "expert"
    path.mkdir(parents=True)
    (path / "manifest.json").write_bytes(b'{"id":"demo"}')
    owner = a.user_repo.create(username="owner", password_hash="h", role="user")
    kb = a.knowledge_repo.create_base(owner_user_id=owner, name="docs")
    doc = a.knowledge_repo.create_document(
        kb_id=kb.id, filename="old.txt", content_type="text/plain", status="ready", byte_size=3
    )
    original = write_document(kb.id, doc.id, doc.filename, b"old")
    report = migration.plan([migration.scan(a, "a"), migration.scan(b, "b")])
    assert all(item["state"] == "ready" for item in report["items"].values())
    for status in ("imported", "already_shared"):
        for name, worker in [("a", a), ("b", b)]:
            results = migration.apply(worker, name, report, migration.digest(report))
            assert set(results.values()) == {status}
    assert original.read_bytes() == b"old"
    assert b.knowledge_repo.pending_index_jobs() == [(kb.id, doc.id)]
    assert (
        SharedResources(b).resolve_tree("skill_package", "pack") / "skills/tool/SKILL.md"
    ).read_bytes() == b"demo"
    assert (
        SharedResources(a).resolve_tree("published_expert", "expert") / "manifest.json"
    ).is_file()
    after = migration.plan([migration.scan(a, "a"), migration.scan(b, "b")])
    assert all(item["state"] == "shared" for item in after["items"].values())
