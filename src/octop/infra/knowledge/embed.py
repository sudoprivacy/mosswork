"""Route knowledge-base embeddings to local ONNX or a configured provider."""

from __future__ import annotations

import hashlib
import json
from functools import lru_cache
from pathlib import Path
from typing import Any

import httpx

from octop.infra.agents.providers.onnx_service import _local_model_snapshot, embed_texts
from octop.infra.agents.providers.opencode_session import ensure_opencode_session_header
from octop.infra.agents.providers.probe import provider_headers
from octop.infra.knowledge.params import get_advanced_settings

# Remote OpenAI-compatible embedding APIs cap the number of inputs per request.
_KNOWLEDGE_EMBEDDING_BATCH_LIMIT = 20


@lru_cache(maxsize=64)
def _model_digest(path: Path, mtime: int, size: int) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def index_profile(services: Any) -> str:
    settings = services.settings_repo
    model = (settings.get("knowledge_embedding_model") or "").strip()
    backend = (settings.get("knowledge_embedding_backend") or "onnx").strip().lower()
    knobs = get_advanced_settings(settings.get)
    profile: dict[str, Any] = {
        "model": model,
        "backend": backend,
        "preprocessing": 1,
        "chunk_size": knobs["chunk_size"],
        "chunk_overlap": knobs["chunk_overlap"],
    }
    if backend == "remote":
        provider_id = (settings.get("knowledge_embedding_provider_id") or "").strip()
        provider = services.provider_repo.get(int(provider_id)) if provider_id.isdigit() else None
        if provider is None:
            raise RuntimeError("knowledge remote embedding provider is not ready")
        profile["provider"] = provider_id
        profile["endpoint"] = hashlib.sha256(provider.base_url.rstrip("/").encode()).hexdigest()
        profile["revision"] = next(
            (
                str(item.get("revision") or item.get("version") or "")
                for item in provider.get_models()
                if item.get("id") == model
            ),
            "",
        )
    else:
        snapshot = _local_model_snapshot(model)
        if snapshot is None:
            raise RuntimeError("knowledge embedding model missing")
        files = {}
        for path in sorted(snapshot.rglob("*")):
            if path.is_file() and path.suffix in {".onnx", ".onnx_data", ".json", ".txt", ".model"}:
                stat = path.stat()
                files[path.relative_to(snapshot).as_posix()] = _model_digest(
                    path, stat.st_mtime_ns, stat.st_size
                )
        profile["files"] = files
    return json.dumps(profile, sort_keys=True, separators=(",", ":"))


def embed_knowledge_texts(services: Any, texts: list[str]) -> list[list[float]]:
    """Embed texts through the selected knowledge embedding backend."""
    settings = services.settings_repo
    backend = (settings.get("knowledge_embedding_backend") or "onnx").strip().lower()
    model = (settings.get("knowledge_embedding_model") or "").strip()
    if backend != "remote":
        return embed_texts(model, texts)

    provider_id = (settings.get("knowledge_embedding_provider_id") or "").strip()
    provider = services.provider_repo.get(int(provider_id)) if provider_id.isdigit() else None
    if provider is None or not provider.base_url or not provider.api_key:
        raise RuntimeError("knowledge remote embedding provider is not ready")
    headers: dict[str, str] = {"Authorization": f"Bearer {provider.api_key}"}
    extra = ensure_opencode_session_header(
        getattr(provider, "name", None),
        provider_headers(provider),
        base_url=provider.base_url,
    )
    if extra:
        headers.update(extra)
    with httpx.Client(timeout=60.0) as client:
        return _embed_remote_batched(client, provider.base_url.rstrip("/"), headers, model, texts)


def _embed_remote_batched(
    client: httpx.Client,
    base: str,
    headers: dict[str, str],
    model: str,
    texts: list[str],
) -> list[list[float]]:
    """Request a remote embedding API in <=batch-limit slices.

    Slices preserve input order so the merged vectors stay aligned with
    ``texts`` for :meth:`KnowledgeIndex.replace_doc_chunks`.
    """
    if not texts:
        return []
    out: list[list[float]] = []
    for start in range(0, len(texts), _KNOWLEDGE_EMBEDDING_BATCH_LIMIT):
        batch = texts[start : start + _KNOWLEDGE_EMBEDDING_BATCH_LIMIT]
        response = client.post(
            f"{base}/embeddings",
            headers=headers,
            json={"model": model, "input": batch},
        )
        response.raise_for_status()
        data = response.json().get("data")
        if not isinstance(data, list):
            raise RuntimeError("knowledge embedding response has no data")
        out.extend(list(item["embedding"]) for item in data)
    if len(out) != len(texts):
        raise RuntimeError("knowledge embedding count mismatch")
    return out
