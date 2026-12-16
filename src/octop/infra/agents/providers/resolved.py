"""Resolved model list across enabled providers."""

from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from functools import cache
from hashlib import sha256
from typing import Any

from octop.infra.agents.providers.model_flags import is_chat_eligible_model
from octop.infra.agents.providers.presets import load_provider_presets
from octop.infra.agents.providers.probe import fetch_openai_compatible_models, provider_headers
from octop.infra.agents.providers.public_catalog import public_model_limits
from octop.infra.agents.providers.reasoning import reasoning_capability

_DISCOVERY_CACHE: OrderedDict[tuple[str, str, bytes], tuple[float, dict[str, Any]]] = OrderedDict()
_DISCOVERY_TTL = 300
_DISCOVERY_TIMEOUT = 8


@cache
def _catalog_windows() -> tuple[dict[tuple[str, str], int], dict[str, set[int]]]:
    by_endpoint: dict[tuple[str, str], int] = {}
    by_model: dict[str, set[int]] = {}
    for preset in load_provider_presets():
        endpoint = preset["base_url"].rstrip("/")
        for model in preset["models"]:
            window = model.get("context_window") or model.get("max_input_tokens")
            if type(window) is int and window > 0:
                model_id = model["id"].casefold()
                by_endpoint[endpoint, model_id] = window
                by_model.setdefault(model_id, set()).add(window)
    return by_endpoint, by_model


def _catalog_window(base_url: str | None, model_id: str) -> int | None:
    by_endpoint, by_model = _catalog_windows()
    key = model_id.casefold()
    exact = by_endpoint.get(((base_url or "").rstrip("/"), key))
    candidates = by_model.get(key, set())
    return exact or (next(iter(candidates)) if len(candidates) == 1 else None)


def _configured_window(model: dict[str, Any]) -> int | None:
    for key in ("context_window", "max_input_tokens"):
        value = model.get(key)
        if type(value) is int and value > 0:
            return value
    return None


def list_resolved_models(providers: list[Any]) -> list[dict[str, Any]]:
    """Return chat-eligible enabled models for providers with credentials.

    Embedding-only models (``embedding: true`` / ``task: embedding`` / ONNX
    local) are excluded so they never appear in chat pickers or auto-route.
    """
    resolved: list[dict[str, Any]] = []
    for provider in providers:
        if not provider.enabled or not provider.api_key:
            continue
        provider_name = str(getattr(provider, "name", "") or "")
        provider_api_key = str(getattr(provider, "api_key", "") or "") or None
        for m in provider.get_models():
            if not is_chat_eligible_model(
                m, provider_name=provider_name, provider_api_key=provider_api_key
            ):
                continue
            # Total context drives the UI ring; prompt and output caps remain
            # separately available for runtime budgeting and model settings.
            window = _configured_window(m) or _catalog_window(provider.base_url, m["id"])
            max_input = m.get("max_input_tokens") or window
            max_output = m.get("max_output_tokens") or m.get("max_tokens")
            resolved.append(
                {
                    "provider_id": provider.id,
                    "provider_name": provider.name,
                    "provider_kind": provider.kind,
                    "model": m["id"],
                    "name": m.get("name") or m["id"],
                    "input": m.get("input") or ["text"],
                    "reasoning": reasoning_capability(m, base_url=provider.base_url) is not None,
                    "reasoning_config": reasoning_capability(m, base_url=provider.base_url),
                    "context_window": window,
                    "max_tokens": max_output,
                    "max_output_tokens": max_output,
                    "max_input_tokens": max_input,
                }
            )
    return resolved


async def _discover_provider_windows(provider: Any) -> dict[str, Any]:
    headers = provider_headers(provider)
    # Cache by endpoint and credentials, including headers that affect routing.
    identity = sha256(repr((provider.api_key, sorted(headers.items()))).encode()).digest()
    key = (provider.name, provider.base_url, identity)
    now = time.monotonic()
    cached = _DISCOVERY_CACHE.get(key)
    if cached and cached[0] > now:
        _DISCOVERY_CACHE.move_to_end(key)
        return cached[1]
    try:
        async with asyncio.timeout(_DISCOVERY_TIMEOUT):
            result = await fetch_openai_compatible_models(
                base_url=provider.base_url,
                api_key=provider.api_key,
                extra_headers=headers,
                provider_name=provider.name,
            )
    except TimeoutError:
        result = {}
    models = {
        model["id"]: model
        for model in result.get("models", [])
        if _configured_window(model) is not None
    }
    _DISCOVERY_CACHE[key] = (time.monotonic() + _DISCOVERY_TTL, models)
    _DISCOVERY_CACHE.move_to_end(key)
    if len(_DISCOVERY_CACHE) > 128:
        _DISCOVERY_CACHE.popitem(last=False)
    return models


async def discover_context_windows(
    models: list[dict[str, Any]], providers: list[Any]
) -> list[dict[str, Any]]:
    """Fill missing model windows from the provider endpoint and public catalog."""
    visible: dict[int, dict[str, dict[str, Any]]] = {}
    for model in models:
        visible.setdefault(model["provider_id"], {})[model["model"]] = model

    async def enrich(provider: Any) -> None:
        if provider.kind not in {"openai", "ollama", "gemini"} or not provider.base_url:
            return
        candidates = visible[provider.id]
        missing = [
            model["id"]
            for model in provider.get_models()
            if model["id"] in candidates and _configured_window(model) is None
        ]
        if not missing:
            return
        discovered = await _discover_provider_windows(provider)
        for model_id in missing:
            if remote := discovered.get(model_id):
                window = _configured_window(remote)
                candidates[model_id]["context_window"] = window
                candidates[model_id]["max_input_tokens"] = remote.get("max_input_tokens", window)

    await asyncio.gather(*(enrich(provider) for provider in providers if provider.id in visible))
    missing = [model for model in models if not model["context_window"]]
    if missing:
        catalog = await public_model_limits()
        for model in missing:
            limits = catalog.get(model["model"].casefold())
            if limits is None:
                continue
            for field, value in limits.items():
                if not model.get(field):
                    model[field] = value
            if not model.get("max_tokens"):
                model["max_tokens"] = model.get("max_output_tokens")
    return models
