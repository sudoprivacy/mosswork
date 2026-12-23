"""Retrieve readable knowledge-base chunks for one chat turn."""

from __future__ import annotations

import asyncio
import heapq
import logging
import math
import struct
from collections import Counter
from collections.abc import Sequence
from typing import Any

from octop.i18n import tr
from octop.infra import shared_resources
from octop.infra.knowledge.citations import append_citations_marker, citations_from_ranked
from octop.infra.knowledge.embed import embed_knowledge_texts, index_profile
from octop.infra.knowledge.gate import assert_knowledge_usable
from octop.infra.knowledge.index import Hit, KnowledgeIndex

DEFAULT_RETRIEVAL_K = 8
DEFAULT_CONTEXT_CHAR_BUDGET = 6000

logger = logging.getLogger(__name__)


async def retrieve_context(
    services: Any,
    *,
    user_id: int,
    is_admin: bool,
    query: str | None,
    knowledge_base_ids: Sequence[str],
    k: int = DEFAULT_RETRIEVAL_K,
    char_budget: int = DEFAULT_CONTEXT_CHAR_BUDGET,
    locale: str = "en",
    visible_bases: Sequence[Any] | None = None,
) -> str:
    """Return formatted readable context, skipping unavailable or failed retrieval."""
    if not (query or "").strip() or not knowledge_base_ids or k <= 0 or char_budget <= 0:
        return ""
    loop = asyncio.get_running_loop()
    try:
        return await loop.run_in_executor(
            None,
            lambda: _retrieve_context_sync(
                services,
                user_id=user_id,
                is_admin=is_admin,
                query=query,
                knowledge_base_ids=knowledge_base_ids,
                k=k,
                char_budget=char_budget,
                locale=locale,
                visible_bases=visible_bases,
            ),
        )
    except Exception:
        logger.warning("knowledge retrieval skipped for user=%s", user_id, exc_info=True)
        if getattr(getattr(services, "db", None), "dialect", None) == "postgresql":
            return tr("knowledge.retrieval.unavailable", locale)
        return ""


def _retrieve_context_sync(
    services: Any,
    *,
    user_id: int,
    is_admin: bool,
    query: str | None,
    knowledge_base_ids: Sequence[str],
    k: int,
    char_budget: int,
    locale: str,
    visible_bases: Sequence[Any] | None,
) -> str:
    if shared_resources.enabled(services):
        try:
            return _shared_context(
                services,
                user_id,
                is_admin,
                (query or "").strip(),
                _unique_ids(knowledge_base_ids),
                k,
                char_budget,
                locale,
                visible_bases,
            )
        except Exception:
            logger.warning("knowledge retrieval unavailable for user=%s", user_id, exc_info=True)
            return tr("knowledge.retrieval.unavailable", locale)
    assert_knowledge_usable(services.settings_repo.get, getattr(services, "provider_repo", None))
    query_vectors = embed_knowledge_texts(services, [(query or "").strip()])
    if not query_vectors:
        return ""

    visible = visible_bases
    if visible is None:
        visible = (
            services.knowledge_repo.list_all()
            if is_admin
            else services.knowledge_repo.list_visible(user_id)
        )
    visible_by_id = {base.id: base for base in visible}
    selected_ids = _unique_ids(knowledge_base_ids)

    ranked: list[tuple[Any, Hit, Any]] = []
    for kb_id in selected_ids:
        base = visible_by_id.get(kb_id)
        if base is None:
            continue
        ready_documents = {
            document.id: document
            for document in services.knowledge_repo.list_documents(kb_id)
            if document.status == "ready" and not document.is_dir
        }
        for hit in KnowledgeIndex(kb_id).search(query_vectors[0], k=k):
            document = ready_documents.get(hit.doc_id)
            if document is not None:
                ranked.append((base, hit, document))

    ranked.sort(key=lambda item: item[1].score, reverse=True)
    return _format_context(ranked[:k], char_budget=char_budget, locale=locale)


def _shared_context(
    services: Any,
    user_id: int,
    is_admin: bool,
    query: str,
    ids: list[str],
    k: int,
    char_budget: int,
    locale: str,
    visible_bases: Sequence[Any] | None,
) -> str:
    repo = services.knowledge_repo
    allowed = set(ids)
    if visible_bases is not None:
        allowed.intersection_update(base.id for base in visible_bases)

    def visible() -> dict[str, Any]:
        rows = repo.list_all() if is_admin else repo.list_visible(user_id)
        return {row.id: row for row in rows if row.id in allowed}

    bases = visible()
    if not bases:
        return ""
    assert_knowledge_usable(services.settings_repo.get, getattr(services, "provider_repo", None))
    profile = index_profile(services)
    (query_vec,) = embed_knowledge_texts(services, [query])
    query_norm = math.hypot(*query_vec)
    if not query_norm or not math.isfinite(query_norm) or profile != index_profile(services):
        return tr("knowledge.retrieval.unavailable", locale)
    ranked: list[tuple[Any, Hit, Any]] = []
    notices: list[str] = []
    for kb_id, base in bases.items():
        docs = {d.id: d for d in repo.list_documents(kb_id) if not d.is_dir}
        ready = {doc_id: d for doc_id, d in docs.items() if d.status == "ready"}
        if docs.keys() - repo.shared_document_ids(kb_id):
            notices.append(tr("knowledge.retrieval.missing", locale, name=base.name))
        if any(d.status == "failed" for d in docs.values()):
            notices.append(tr("knowledge.retrieval.failed", locale, name=base.name))
        if any(d.status in ("pending", "processing") for d in docs.values()):
            notices.append(tr("knowledge.retrieval.building", locale, name=base.name))
        if not ready:
            continue
        if (
            profile != repo.index_profile(kb_id)
            or base.embedding_dim != len(query_vec)
            or base.embedding_model != services.settings_repo.get("knowledge_embedding_model")
        ):
            notices.append(tr("knowledge.retrieval.mismatch", locale, name=base.name))
            continue
        counts: Counter[str] = Counter()
        top: list[tuple[float, str, int, str]] = []
        for doc_id, ordinal, content, blob in repo.index_chunks(kb_id, profile):
            if doc_id not in ready or len(blob) != len(query_vec) * 4:
                continue
            vector = struct.unpack(f"<{len(query_vec)}f", blob)
            norm = math.hypot(*vector)
            score = math.sumprod(vector, query_vec) / (norm * query_norm) if norm else 0.0
            if not math.isfinite(score):
                continue
            counts[doc_id] += 1
            heapq.heappush(top, (score, doc_id, ordinal, content))
            if len(top) > k:
                heapq.heappop(top)
        current = {d.id: d for d in repo.list_documents(kb_id) if d.status == "ready"}
        if any(
            not d.chunk_count or counts[key] != d.chunk_count or current.get(key) != d
            for key, d in ready.items()
        ):
            notices.append(tr("knowledge.retrieval.missing", locale, name=base.name))
            continue
        for score, doc_id, ordinal, text in top:
            hit = Hit(f"{doc_id}:{ordinal}", doc_id, ordinal, text, score, {})
            ranked.append((base, hit, ready[doc_id]))
    if bases.keys() - visible().keys() or index_profile(services) != profile:
        return tr("knowledge.retrieval.unavailable", locale)
    ranked.sort(key=lambda item: item[1].score, reverse=True)
    context = _format_context(ranked[:k], char_budget=char_budget, locale=locale)
    return "\n".join(filter(None, [*notices, context]))


def _unique_ids(ids: Sequence[str]) -> list[str]:
    return list(dict.fromkeys(str(kb_id).strip() for kb_id in ids if str(kb_id).strip()))


def _format_context(
    ranked: Sequence[tuple[Any, Hit, Any]], *, char_budget: int, locale: str
) -> str:
    sections: list[str] = []
    included: list[tuple[Any, Hit, Any]] = []
    remaining = char_budget
    for base, hit, document in ranked:
        citation = tr(
            "knowledge.retrieval.citation",
            locale,
            name=base.name,
            filename=document.filename,
            ordinal=hit.ordinal + 1,
        )
        if remaining <= len(citation):
            break
        text = hit.text.strip()[: remaining - len(citation)]
        if not text:
            continue
        section = f"{citation}{text}"
        sections.append(section)
        included.append((base, hit, document))
        remaining -= len(section)
    if not sections:
        return ""
    body = tr("knowledge.retrieval.preamble", locale) + "\n\n" + "\n\n".join(sections)
    return append_citations_marker(body, citations_from_ranked(included))
