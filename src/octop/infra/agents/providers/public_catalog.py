"""Public canonical model metadata from Models.dev and OpenRouter."""

from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx

_MODELS_DEV_URL = "https://models.dev/models.json?type=all"
_OPENROUTER_URL = "https://openrouter.ai/api/v1/models"
_CATALOG_TTL = 3600
_RETRY_AFTER = 60
_catalog: dict[str, dict[str, Any]] = {}
_sources: dict[str, tuple[float, dict[str, dict[str, Any]]]] = {}
_refresh_lock = asyncio.Lock()


def _index_models(payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
    indexed: dict[str, dict[str, Any]] = {}
    for canonical_id, model in payload.items():
        if not isinstance(model, dict) or "/" not in canonical_id:
            continue
        key = canonical_id.casefold()
        limits = model.get("limit")
        limits = limits if isinstance(limits, dict) else {}
        normalized: dict[str, Any] = {
            target: value
            for source, target in (
                ("context", "context_window"),
                ("input", "max_input_tokens"),
                ("output", "max_output_tokens"),
            )
            if type(value := limits.get(source)) is int and value > 0
        }
        modalities = model.get("modalities")
        inputs = modalities.get("input") if isinstance(modalities, dict) else None
        if isinstance(inputs, list) and inputs and all(isinstance(v, str) for v in inputs):
            normalized["input"] = inputs
        if isinstance(model.get("reasoning"), bool):
            normalized["reasoning"] = model["reasoning"]
        indexed[key] = normalized
    return indexed


def _index_openrouter(payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
    rows = payload.get("data")
    if not isinstance(rows, list):
        return {}
    indexed = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(model_id := row.get("id"), str):
            continue
        if "/" not in model_id:
            continue
        metadata: dict[str, Any] = {"openrouter": row}
        architecture = row.get("architecture")
        inputs = architecture.get("input_modalities") if isinstance(architecture, dict) else None
        if isinstance(inputs, list) and inputs and all(isinstance(v, str) for v in inputs):
            metadata["input"] = inputs
        context = row.get("context_length")
        if type(context) is int and context > 0:
            metadata["context_window"] = context
        provider = row.get("top_provider")
        output = provider.get("max_completion_tokens") if isinstance(provider, dict) else None
        if type(output) is int and output > 0:
            metadata["max_output_tokens"] = output
        indexed[model_id.casefold()] = metadata
    return indexed


async def _refresh_source(client: httpx.AsyncClient, url: str) -> None:
    expires_at, cached = _sources.get(url, (0.0, {}))
    if time.monotonic() < expires_at:
        return
    try:
        async with asyncio.timeout(6):
            response = await client.get(url)
            response.raise_for_status()
            payload = response.json()
    except (httpx.HTTPError, TimeoutError, ValueError):
        payload = None
    index = _index_models if url == _MODELS_DEV_URL else _index_openrouter
    refreshed = index(payload) if isinstance(payload, dict) else {}
    ttl = _CATALOG_TTL if refreshed else _RETRY_AFTER
    _sources[url] = (time.monotonic() + ttl, refreshed or cached)


def cached_public_model_metadata() -> dict[str, dict[str, Any]]:
    """Return the last public catalog snapshot without fetching."""
    return _catalog


async def public_model_metadata() -> dict[str, dict[str, Any]]:
    """Cache canonical and unambiguous short IDs, retaining data on refresh failure."""
    global _catalog
    urls = (_MODELS_DEV_URL, _OPENROUTER_URL)
    if all(time.monotonic() < _sources.get(url, (0.0, {}))[0] for url in urls):
        return _catalog
    async with _refresh_lock:
        if all(time.monotonic() < _sources.get(url, (0.0, {}))[0] for url in urls):
            return _catalog
        async with httpx.AsyncClient(follow_redirects=True) as client:
            await asyncio.gather(*(_refresh_source(client, url) for url in urls))
        models_dev = _sources[_MODELS_DEV_URL][1]
        openrouter = _sources[_OPENROUTER_URL][1]
        canonical = dict(openrouter)
        for model_id, metadata in models_dev.items():
            canonical[model_id] = {**canonical.get(model_id, {}), **metadata}
        short_ids: dict[str, list[str]] = {}
        for model_id in canonical:
            short_ids.setdefault(model_id.split("/", 1)[1], []).append(model_id)
        _catalog = {key: metadata for key, metadata in canonical.items() if metadata}
        for short_id, model_ids in short_ids.items():
            if len(model_ids) == 1 and model_ids[0] in _catalog:
                _catalog.setdefault(short_id, _catalog[model_ids[0]])
        return _catalog
