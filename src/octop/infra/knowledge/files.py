"""Filesystem layout and safe document persistence for knowledge bases."""

from __future__ import annotations

import hashlib
import shutil
import tempfile
from pathlib import Path
from typing import Any

from octop.infra import shared_resources
from octop.infra.db.repos.knowledge import KnowledgeDocumentRow
from octop.infra.utils.paths import PathLayout


def knowledge_base_dir(kb_id: str) -> Path:
    return PathLayout.from_env().knowledge_dir / kb_id


def documents_dir(kb_id: str) -> Path:
    path = knowledge_base_dir(kb_id) / "docs"
    path.mkdir(parents=True, exist_ok=True)
    return path


def document_path(kb_id: str, doc_id: str, filename: str) -> Path:
    suffix = Path(filename).suffix.lower()
    return documents_dir(kb_id) / f"{doc_id}{suffix}"


def store_original(services: Any, content: bytes) -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as scratch:
        path = Path(scratch) / "original"
        path.write_bytes(content)
        manifest = shared_resources.SharedResources(services).put_file(path)
    if (
        manifest["size"] != len(content)
        or manifest["sha256"] != hashlib.sha256(content).hexdigest()
    ):
        raise ValueError("knowledge document checksum mismatch")
    return manifest


def resolve_original(services: Any, document: KnowledgeDocumentRow) -> Path:
    if not shared_resources.enabled(services):
        return document_path(document.kb_id, document.id, document.filename)
    manifest = services.knowledge_repo.source_manifest(document.id)
    if manifest is None:
        raise FileNotFoundError("knowledge document original needs migration")
    digest = document.content_hash
    if (
        len(digest) != 64
        or any(c not in "0123456789abcdef" for c in digest)
        or manifest["sha256"] != digest
        or manifest["size"] != document.byte_size
    ):
        raise ValueError("knowledge document checksum mismatch")
    # Content-specific paths keep concurrent readers of an older revision isolated.
    suffix = Path(document.filename).suffix.lower()
    path = knowledge_base_dir(document.kb_id) / "cache" / document.id / f"{digest}{suffix}"
    path.parent.mkdir(parents=True, exist_ok=True)
    shared_resources.SharedResources(services).materialize_file(manifest, path)
    return path


def import_legacy_document(services: Any, kb_id: str, doc_id: str, expected_sha256: str) -> None:
    """Import an operator-verified local original without modifying the legacy directory."""
    repo = services.knowledge_repo
    document = repo.get_document(doc_id)
    if document is None or document.kb_id != kb_id or document.is_dir:
        raise LookupError("knowledge document not found")
    existing = repo.source_manifest(doc_id)
    if existing is not None:
        if existing["sha256"] == expected_sha256 == document.content_hash:
            return
        raise ValueError("knowledge document was already imported with another checksum")
    path = document_path(kb_id, doc_id, document.filename)
    if path.is_symlink() or not path.resolve().is_relative_to(
        PathLayout.from_env().knowledge_dir.resolve()
    ):
        raise ValueError("invalid knowledge document path")
    with path.open("rb") as handle:
        digest = hashlib.file_digest(handle, "sha256").hexdigest()
    if (
        path.stat().st_size != document.byte_size
        or digest != expected_sha256
        or document.content_hash not in ("", digest)
    ):
        raise ValueError("knowledge document checksum mismatch")
    manifest = shared_resources.SharedResources(services).put_file(path)
    if manifest["sha256"] != digest or manifest["size"] != document.byte_size:
        raise ValueError("knowledge document changed during import")
    repo.replace_source(document, manifest, importing=True)


def write_document(kb_id: str, doc_id: str, filename: str, content: bytes) -> Path:
    path = document_path(kb_id, doc_id, filename)
    path.write_bytes(content)
    return path


def delete_document_file(kb_id: str, doc_id: str, filename: str) -> None:
    document_path(kb_id, doc_id, filename).unlink(missing_ok=True)


def delete_knowledge_base_files(kb_id: str) -> None:
    shutil.rmtree(knowledge_base_dir(kb_id), ignore_errors=True)
