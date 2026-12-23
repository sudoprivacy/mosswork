import hashlib
import os
import shutil

import pytest

from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import SqlitePool
from octop.infra.db.repos.execution import ExecutionConflict
from octop.infra.db.services import RepoBundle
from octop.infra.shared_resources import CHUNK_SIZE, SharedResources


@pytest.fixture
def cluster(tmp_path, monkeypatch):
    monkeypatch.delenv("MOSSWORK_SOURCE_S3_BUCKET", raising=False)
    db = SqlitePool(tmp_path / "test.db")
    try:
        run_migrations(db)
        repos = RepoBundle.from_pool(db)
        yield repos, SharedResources(repos, tmp_path / "a"), SharedResources(repos, tmp_path / "b")
    finally:
        db.close()


def test_large_file_is_deduplicated_and_atomic(cluster, tmp_path):
    repos, a, b = cluster
    file = tmp_path / "large"
    with file.open("wb") as stream:
        stream.truncate(CHUNK_SIZE * 8 + 1)
    repos.settings_repo.set("source_objects.max_bytes", str(CHUNK_SIZE + 1))
    manifest = a.put_file(file)
    assert len(manifest["chunks"]) == 9
    assert a.put_file(file) == manifest
    with repos.db.connect() as c:
        row = c.execute("SELECT used_bytes,object_count FROM source_object_budget").fetchone()
        assert (row[0], row[1]) == (CHUNK_SIZE + 1, 2)
    target = tmp_path / "download"
    b.materialize_file(manifest, target)
    with target.open("rb") as stream:
        assert hashlib.file_digest(stream, "sha256").hexdigest() == manifest["sha256"]
    target.write_bytes(b"old")
    with pytest.raises(ValueError):
        b.materialize_file({**manifest, "sha256": "wrong"}, target)
    assert target.read_bytes() == b"old"


def test_version_rollback_cache_and_withdrawal(cluster, tmp_path):
    repos, a, b = cluster
    args = ("skill_package", "pkg")
    root = tmp_path / "draft"
    file = root / "skills" / "demo" / "SKILL.md"
    file.parent.mkdir(parents=True)
    file.write_bytes(b"first")
    v1 = a.publish_tree(*args, root, expected=None)
    first = b.resolve_tree(*args)
    assert (first / file.relative_to(root)).read_bytes() == b"first"
    shutil.rmtree(first)
    assert b.resolve_tree(*args) == first
    file.write_bytes(b"second")
    repos.settings_repo.set("source_objects.max_count", "1")
    with pytest.raises(OSError, match="quota"):
        a.publish_tree(*args, root, expected=v1)
    assert b.version(*args) == v1
    repos.settings_repo.set("source_objects.max_count", "2")

    def fail(conn):
        conn.execute("UPDATE settings SET value='100' WHERE key='source_objects.max_count'")
        raise RuntimeError

    with pytest.raises(RuntimeError):
        a.publish_tree(*args, root, expected=v1, write=fail)
    assert repos.settings_repo.get("source_objects.max_count") == "2"
    assert b.version(*args) == v1
    v2 = b.publish_tree(*args, root, expected=v1)
    with pytest.raises(ExecutionConflict):
        a.publish_tree(*args, root, expected=v1)
    assert b.resolve_tree(*args, version=v1) == first
    assert (a.resolve_tree(*args) / file.relative_to(root)).read_bytes() == b"second"
    a.withdraw(*args, expected=v2)
    assert b.has_history(*args)
    with pytest.raises(FileNotFoundError):
        b.resolve_tree(*args)
    with pytest.raises(ExecutionConflict):
        b.publish_tree(*args, root, expected=None)


@pytest.mark.skipif(os.name != "posix", reason="POSIX symbolic links")
def test_symlinks_and_traversal_rejected(cluster, tmp_path):
    _, a, b = cluster
    root = tmp_path / "draft"
    root.mkdir()
    (root / "jump").symlink_to(tmp_path)
    with pytest.raises(ValueError):
        a.publish_tree("skill_package", "test", root, expected=None)
    with pytest.raises(ValueError):
        b.resolve_tree("skill_package", "../outside")
