"""Public canonical model limits from Models.dev."""

from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx

_CATALOG_URL = "https://models.dev/models.json?type=all"
_CATALOG_TTL = 3600
_RETRY_AFTER = 60
_catalog: dict[str, dict[str, int]] = {}
_refresh_at = 0.0
_refresh_lock = asyncio.Lock()


def _index_limits(payload: dict[str, Any]) -> dict[str, dict[str, int]]:
    indexed: dict[str, dict[str, int]] = {}
    short_ids: dict[str, list[str]] = {}
    for canonical_id, model in payload.items():
        if not isinstance(model, dict) or "/" not in canonical_id:
            continue
        key = canonical_id.casefold()
        short_ids.setdefault(key.split("/", 1)[1], []).append(key)
        limits = model.get("limit")
        if not isinstance(limits, dict):
            continue
        normalized = {
            target: value
            for source, target in (
                ("context", "context_window"),
                ("input", "max_input_tokens"),
                ("output", "max_output_tokens"),
            )
            if type(value := limits.get(source)) is int and value > 0
        }
        if "context_window" in normalized:
            indexed[key] = normalized
    for short_id, canonical_ids in short_ids.items():
        if len(canonical_ids) == 1 and canonical_ids[0] in indexed:
            indexed.setdefault(short_id, indexed[canonical_ids[0]])
    return indexed


async def public_model_limits() -> dict[str, dict[str, int]]:
    """Cache canonical and unambiguous short IDs, retaining data on refresh failure."""
    global _catalog, _refresh_at
    if time.monotonic() < _refresh_at:
        return _catalog
    async with _refresh_lock:
        if time.monotonic() < _refresh_at:
            return _catalog
        try:
            async with asyncio.timeout(6), httpx.AsyncClient(follow_redirects=True) as client:
                response = await client.get(_CATALOG_URL)
                response.raise_for_status()
                payload = response.json()
        except (httpx.HTTPError, TimeoutError, ValueError):
            payload = None
        if isinstance(payload, dict) and (limits := _index_limits(payload)):
            _catalog = limits
            _refresh_at = time.monotonic() + _CATALOG_TTL
        else:
            _refresh_at = time.monotonic() + _RETRY_AFTER
        return _catalog
