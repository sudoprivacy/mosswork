"""Two isolated worker disks using a common SQL repository and object store."""

from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from octop.infra import shared_resources
from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import SqlitePool
from octop.infra.db.repos.knowledge import KnowledgeRepo
from octop.infra.db.repos.source_objects import SourceObjectRepo
from octop.infra.db.repos.users import UserRepo
from octop.infra.knowledge import jobs, retrieve, service
from octop.infra.knowledge.files import import_legacy_document, write_document
from octop.infra.knowledge.service import KnowledgeService


@pytest.fixture
def site(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("MOSSWORK_HOME", str(tmp_path / "a"))
    db = SqlitePool(tmp_path / "cluster.db")
    run_migrations(db)
    owner = UserRepo(db).create(username="owner", password_hash="h", role="user")
    user = UserRepo(db).create(username="other", password_hash="h", role="user")
    repo = KnowledgeRepo(db)
    settings = {
        "knowledge_embedding_backend": "remote",
        "knowledge_embedding_provider_id": "1",
        "knowledge_embedding_model": "fixture",
    }
    provider = SimpleNamespace(base_url="http://test.invalid", get_models=lambda: [])
    services = SimpleNamespace(
        knowledge_repo=repo,
        source_objects=SourceObjectRepo(db),
        resource_versions=None,
        provider_repo=SimpleNamespace(get=lambda _id: provider),
        settings_repo=settings,
    )
    monkeypatch.setattr(shared_resources, "enabled", lambda _s: True)
    for module in (service, jobs, retrieve):
        monkeypatch.setattr(module, "assert_knowledge_usable", lambda *_a: None)
    for module in (jobs, retrieve):
        monkeypatch.setattr(
            module, "embed_knowledge_texts", lambda _s, texts: [[1.0, 0.0] for _ in texts]
        )
    api = KnowledgeService(services)
    base = api.create_base(owner_user_id=owner, name="Docs")
    doc = api.create_text_document(
        base.id, actor_user_id=owner, name="page", format="md", content="first"
    )

    def search(user_id: int = owner) -> str:
        return asyncio.run(
            retrieve.retrieve_context(
                services,
                user_id=user_id,
                is_admin=False,
                query="question",
                visible_bases=[base],
                knowledge_base_ids=[base.id],
            )
        )

    return SimpleNamespace(
        repo=repo,
        db=db,
        services=services,
        owner=owner,
        user=user,
        api=api,
        kb=base.id,
        doc=doc.id,
        search=search,
        settings=settings,
    )


def test_shared_index_cold_read_and_revocation(
    site: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = site
    assert "in progress" in s.search()
    jobs.process_document(s.services, s.kb, s.doc)
    monkeypatch.setenv("MOSSWORK_HOME", str(tmp_path / "b"))
    assert "first" in s.search()
    assert s.api.preview_document(s.kb, s.doc, actor_user_id=s.owner)["text"] == "first"
    assert s.api.document_has_original(s.repo.get_document(s.doc))
    assert not list(tmp_path.rglob("index.sqlite"))
    s.repo.replace_user_bases(s.user, [s.kb], actor="test")
    assert "first" in s.search(s.user)
    s.repo.replace_user_bases(s.user, [], actor="test")
    assert s.search(s.user) == ""
    with pytest.raises(PermissionError):
        s.api.resolve_document_file(s.kb, s.doc, actor_user_id=s.user)
    s.api.update_text_document(s.kb, s.doc, actor_user_id=s.owner, content="second")
    assert "first" not in s.search()
    jobs.process_document(s.services, s.kb, s.doc)
    monkeypatch.setenv("MOSSWORK_HOME", str(tmp_path / "a"))
    assert s.api.read_text_document(s.kb, s.doc, actor_user_id=s.owner)["text"] == "second"
    assert "second" in s.search()
    s.api.delete_document(s.kb, s.doc, actor_user_id=s.owner)
    assert s.search() == ""
    with s.db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM knowledge_document_chunks").fetchone()[0] == 0


def test_expired_claim_edit_delete_and_reindex_fence_late_writes(site: Any) -> None:
    s = site
    repo = s.repo
    old = repo.claim_index(s.kb, s.doc, lease_seconds=90)
    assert repo.renew_index(old, lease_seconds=120)
    assert not repo.pending_index_jobs()
    assert repo.claim_index(s.kb, s.doc, lease_seconds=30) is None
    with s.db.transaction() as conn:
        conn.execute("UPDATE knowledge_document_sources SET lease_until = 0")
    assert not repo.renew_index(old, lease_seconds=120)
    assert repo.pending_index_jobs() == [(s.kb, s.doc)]
    current = repo.claim_index(s.kb, s.doc, lease_seconds=90)
    assert not repo.finish_index(old, error="late")
    assert repo.renew_index(current, lease_seconds=120)
    s.api.update_text_document(s.kb, s.doc, actor_user_id=s.owner, content="second")
    assert not repo.finish_index(current, error="late")
    claim = repo.claim_index(s.kb, s.doc, lease_seconds=90)
    assert claim.revision != current.revision
    repo.reindex_all_documents("fixture")
    assert not repo.finish_index(claim, error="late")
    claim = repo.claim_index(s.kb, s.doc, lease_seconds=90)
    s.api.delete_document(s.kb, s.doc, actor_user_id=s.owner)
    assert not repo.finish_index(claim, error="late")


def test_detect_incomplete_or_incompatible_index(
    site: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = site
    jobs.process_document(s.services, s.kb, s.doc)
    s.settings["knowledge_embedding_model"] = "same-dimension-other-model"
    assert "does not match" in s.search()
    s.settings["knowledge_embedding_model"] = "fixture"
    with s.db.transaction() as conn:
        conn.execute("DELETE FROM knowledge_document_chunks")
    assert "missing" in s.search()
    monkeypatch.setattr(retrieve, "embed_knowledge_texts", lambda *_a: [])
    assert "unavailable" in s.search()


def test_model_is_pinned_before_first_claim_and_changed_by_full_rebuild(site: Any) -> None:
    site.settings["knowledge_embedding_model"] = "other"
    with pytest.raises(ValueError, match="profile mismatch"):
        jobs.process_document(site.services, site.kb, site.doc)
    assert site.repo.pending_index_jobs() == [(site.kb, site.doc)]
    assert site.api.reindex_shared_base(site.kb, actor_user_id=site.owner, is_admin=False) == 1
    jobs.process_document(site.services, site.kb, site.doc)
    assert "first" in site.search()


def test_legacy_original_requires_matching_checksum_and_owner(site: Any) -> None:
    s = site
    doc = s.repo.create_document(
        kb_id=s.kb, filename="old.txt", content_type="text/plain", byte_size=3
    )
    path = write_document(s.kb, doc.id, doc.filename, b"old")
    digest = hashlib.sha256(b"old").hexdigest()
    with pytest.raises(LookupError):
        import_legacy_document(s.services, "wrong", doc.id, digest)
    with pytest.raises(ValueError, match="checksum"):
        import_legacy_document(s.services, s.kb, doc.id, "0" * 64)
    for _ in range(2):
        import_legacy_document(s.services, s.kb, doc.id, digest)
    assert path.read_bytes() == b"old"
    jobs.process_document(s.services, s.kb, doc.id)
    assert "old" in s.search()
