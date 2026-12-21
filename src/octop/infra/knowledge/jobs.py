"""Document indexing, with database claims for multi-worker sites."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import struct
from functools import partial
from typing import Any

from octop.infra import shared_resources
from octop.infra.db.repos.knowledge import IndexClaim
from octop.infra.knowledge.chunk import chunk_text
from octop.infra.knowledge.embed import embed_knowledge_texts, index_profile
from octop.infra.knowledge.files import resolve_original
from octop.infra.knowledge.gate import assert_knowledge_usable
from octop.infra.knowledge.index import KnowledgeIndex
from octop.infra.knowledge.ocr import optional_ocr_extractor
from octop.infra.knowledge.params import get_advanced_settings
from octop.infra.knowledge.parse import parse_document

# Parsing/OCR also consumes memory; only one document should be in flight.
INDEX_CONCURRENCY = 1
LEASE_SECONDS = 90
logger = logging.getLogger(__name__)
_index_semaphore: asyncio.Semaphore | None = None


def reset_index_semaphore_for_tests() -> None:
    """Drop the cached semaphore so tests can change INDEX_CONCURRENCY."""
    global _index_semaphore
    _index_semaphore = None


def _get_index_semaphore() -> asyncio.Semaphore:
    global _index_semaphore
    if _index_semaphore is None:
        _index_semaphore = asyncio.Semaphore(INDEX_CONCURRENCY)
    return _index_semaphore


def process_document(services: Any, kb_id: str, doc_id: str) -> None:
    """Synchronously parse, embed, and atomically replace one document's chunks."""
    if shared_resources.enabled(services):
        claim = _claim(services, kb_id, doc_id)
        if claim:
            _process(services, kb_id, doc_id, claim)
        return
    _process(services, kb_id, doc_id, None)


def _claim(services: Any, kb_id: str, doc_id: str) -> IndexClaim | None:
    repo = services.knowledge_repo
    assert_knowledge_usable(services.settings_repo.get, getattr(services, "provider_repo", None))
    profile = index_profile(services)
    if repo.index_profile(kb_id) not in (None, profile):
        raise ValueError("knowledge embedding profile mismatch")
    claim: IndexClaim | None = repo.claim_index(kb_id, doc_id, lease_seconds=LEASE_SECONDS)
    return claim


def _process(services: Any, kb_id: str, doc_id: str, claim: IndexClaim | None) -> None:
    repo = services.knowledge_repo
    if not claim:
        assert_knowledge_usable(
            services.settings_repo.get, getattr(services, "provider_repo", None)
        )
    document = repo.get_document(doc_id)
    base = repo.get_base(kb_id)
    if document is None or document.kb_id != kb_id or base is None:
        raise LookupError("knowledge document or base not found")
    if document.is_dir:
        return
    if not claim:
        repo.update_document(doc_id, status="processing", error_message="")
    try:
        profile = index_profile(services) if claim else ""
        path = resolve_original(services, document)
        text = parse_document(path, ocr=optional_ocr_extractor(services))
        knobs = get_advanced_settings(services.settings_repo.get)
        chunks = chunk_text(text, size=knobs["chunk_size"], overlap=knobs["chunk_overlap"])
        if not (text or "").strip() or not chunks:
            raise ValueError("knowledge document has no extractable text")
        embeddings = embed_knowledge_texts(services, chunks)
        dimension = len(embeddings[0]) if embeddings else 0
        if claim:
            if (
                not dimension
                or len(chunks) != len(embeddings)
                or any(len(v) != dimension or not all(map(math.isfinite, v)) for v in embeddings)
            ):
                raise ValueError("knowledge embedding dimension mismatch")
            packed = [
                (chunk, struct.pack(f"<{dimension}f", *vec))
                for chunk, vec in zip(chunks, embeddings, strict=True)
            ]
            if index_profile(services) != profile:
                raise ValueError("knowledge embedding profile changed during indexing")
            repo.finish_index(
                claim,
                chunks=packed,
                dimension=dimension,
                profile=profile,
                model=json.loads(profile)["model"],
            )
            return
        KnowledgeIndex(kb_id).replace_doc_chunks(doc_id, chunks, embeddings)
        repo.update_document(doc_id, status="ready", error_message="", chunk_count=len(chunks))
        if dimension and base.embedding_dim != dimension:
            repo.update_base(kb_id, embedding_dim=dimension)
    except Exception as exc:
        if claim:
            repo.finish_index(claim, error=type(exc).__name__)
        else:
            repo.update_document(doc_id, status="failed", error_message=str(exc), chunk_count=0)
        raise


def enqueue_index_document(services: Any, kb_id: str, doc_id: str) -> asyncio.Task[None]:
    """Schedule CPU- and I/O-bound indexing outside the event loop."""
    loop = asyncio.get_running_loop()
    sem = _get_index_semaphore()

    async def _run() -> None:
        async with sem:
            if not await loop.run_in_executor(None, shared_resources.enabled, services):
                await loop.run_in_executor(None, process_document, services, kb_id, doc_id)
                return
            claim = await loop.run_in_executor(None, _claim, services, kb_id, doc_id)
            if not claim:
                return
            work = loop.run_in_executor(None, _process, services, kb_id, doc_id, claim)
            renew = partial(services.knowledge_repo.renew_index, claim, lease_seconds=LEASE_SECONDS)
            while not work.done():
                done, _ = await asyncio.wait([work], timeout=LEASE_SECONDS / 3)
                if not done and not await loop.run_in_executor(None, renew):
                    break
            await work

    return asyncio.create_task(_run())


def reindex_all_documents(services: Any, embedding_model: str) -> None:
    """Reset every index to use ``embedding_model`` and schedule fresh work."""
    documents = services.knowledge_repo.reindex_all_documents(embedding_model)
    if shared_resources.enabled(services):
        return
    for document in documents:
        enqueue_index_document(services, document.kb_id, document.id)


def resume_pending_index_jobs(services: Any) -> None:
    """Resume pending work and jobs interrupted by a prior process shutdown."""
    if shared_resources.enabled(services):
        return
    documents = services.knowledge_repo.resume_pending_documents()
    for document in documents:
        enqueue_index_document(services, document.kb_id, document.id)


async def recover_index_jobs(services: Any) -> None:
    """Poll for missed notifications and expired claims without resetting live jobs."""
    loop = asyncio.get_running_loop()
    while True:
        try:
            jobs = await loop.run_in_executor(None, services.knowledge_repo.pending_index_jobs)
            for kb_id, doc_id in jobs:
                try:
                    await enqueue_index_document(services, kb_id, doc_id)
                except Exception:
                    logger.warning(
                        "Knowledge indexing failed for %s/%s", kb_id, doc_id, exc_info=True
                    )
        except Exception:
            logger.exception("Knowledge index recovery failed")
        await asyncio.sleep(10)
