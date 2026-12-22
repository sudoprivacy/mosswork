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
from octop.infra.agents.providers.public_catalog import (
    cached_public_model_metadata,
    public_model_metadata,
)
from octop.infra.agents.providers.reasoning import listed_reasoning, reasoning_capability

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


def _has_reasoning_metadata(model: dict[str, Any]) -> bool:
    options = model.get("options")
    return (
        model.get("reasoning") is False
        or isinstance(model.get("reasoning_config"), dict)
        or (isinstance(options, dict) and isinstance(options.get("thinking"), dict))
    )


def _has_configured_efforts(model: dict[str, Any]) -> bool:
    profile = model.get("reasoning_config")
    return (
        model.get("reasoning") is not False
        and isinstance(profile, dict)
        and profile.get("effort_type", "enum") == "enum"
        and bool(profile.get("efforts"))
    )


@cache
def _preset_models() -> dict[tuple[str, str], dict[str, Any]]:
    return {
        (preset["base_url"].rstrip("/"), model["id"].casefold()): model
        for preset in load_provider_presets()
        for model in preset["models"]
    }


def _preset_for(provider: Any, model_id: str) -> dict[str, Any]:
    return _preset_models().get(((provider.base_url or "").rstrip("/"), model_id.casefold()), {})


def _configured_inputs(model: dict[str, Any]) -> list[str] | None:
    inputs = model.get("input")
    if inputs == ["text"] and model.get("input_override") is not True:
        # Older editors inserted this value even when no input override was selected.
        return None
    return inputs or None


def _resolved_inputs(
    provider: Any, model: dict[str, Any], remote: dict[str, Any], public: dict[str, Any]
) -> list[str] | None:
    return (
        _configured_inputs(model)
        or remote.get("input")
        or public.get("input")
        or _preset_for(provider, model["id"]).get("input")
    )


def cached_model_inputs(provider: Any, model: dict[str, Any]) -> list[str] | None:
    cached = _DISCOVERY_CACHE.get(_discovery_key(provider))
    model_id = model["id"]
    remote = cached[1].get(model_id, {}) if cached else {}
    public = cached_public_model_metadata().get(model_id.casefold(), {})
    return _resolved_inputs(provider, model, remote, public)


def _public_reasoning(provider: Any, model: dict[str, Any]) -> dict[str, Any]:
    router = model.get("openrouter")
    if isinstance(router, dict):
        metadata = listed_reasoning(router, base_url=provider.base_url, public=True)
        if provider.kind in {"openai", "gemini"} or "reasoning_config" not in metadata:
            return metadata or model
        return {"reasoning": True}
    return model


def _resolve_reasoning(
    model: dict[str, Any],
    base_url: str | None,
    *fallbacks: dict[str, Any],
) -> dict[str, Any] | None:
    if _has_reasoning_metadata(model):
        return reasoning_capability(model, base_url=base_url)
    declared = model.get("reasoning")
    for fallback in fallbacks:
        profile = fallback.get("reasoning_config")
        if fallback.get("reasoning") is False or (
            isinstance(profile, dict) and profile.get("supported") is False
        ):
            if declared is not True:
                return None
            continue
        if isinstance(profile, dict):
            return reasoning_capability(
                {"id": model["id"], "reasoning_config": profile}, base_url=base_url
            )
        if fallback.get("reasoning") is True:
            declared = True
    legacy = reasoning_capability(model, base_url=base_url)
    if legacy is not None:
        return legacy
    if declared is True:
        return reasoning_capability({"reasoning_config": {"adapter": "status_only"}})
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
            capability = reasoning_capability(m, base_url=provider.base_url)
            resolved.append(
                {
                    "provider_id": provider.id,
                    "provider_name": provider.name,
                    "provider_kind": provider.kind,
                    "model": m["id"],
                    "name": m.get("name") or m["id"],
                    "input": m.get("input") or ["text"],
                    "reasoning": capability is not None,
                    "reasoning_config": capability,
                    "context_window": window,
                    "max_tokens": max_output,
                    "max_output_tokens": max_output,
                    "max_input_tokens": max_input,
                }
            )
    return resolved


def _discovery_key(provider: Any) -> tuple[str, str, bytes]:
    headers = provider_headers(provider)
    # Cache by endpoint and credentials, including headers that affect routing.
    identity = sha256(repr((provider.api_key, sorted(headers.items()))).encode()).digest()
    return (provider.name, provider.base_url, identity)


async def _discover_provider_models(provider: Any) -> dict[str, Any]:
    if provider.kind not in {"openai", "ollama", "gemini"} or not provider.base_url:
        return {}
    key = _discovery_key(provider)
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
                extra_headers=provider_headers(provider),
                provider_name=provider.name,
            )
    except TimeoutError:
        result = {}
    models = {model["id"]: model for model in result.get("models", [])}
    _DISCOVERY_CACHE[key] = (time.monotonic() + _DISCOVERY_TTL, models)
    _DISCOVERY_CACHE.move_to_end(key)
    if len(_DISCOVERY_CACHE) > 128:
        _DISCOVERY_CACHE.popitem(last=False)
    return models


async def resolve_model_reasoning(provider: Any, model: dict[str, Any]) -> dict[str, Any] | None:
    if _has_reasoning_metadata(model) and not _has_configured_efforts(model):
        return reasoning_capability(model, base_url=provider.base_url)
    remote = (await _discover_provider_models(provider)).get(model["id"], {})
    return await _reasoning_with_catalog(provider, model, remote)


async def _reasoning_with_catalog(
    provider: Any,
    model: dict[str, Any],
    remote: dict[str, Any],
    public: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    if _has_reasoning_metadata(model) and not _has_configured_efforts(model):
        return _resolve_reasoning(model, provider.base_url, remote)
    if _has_configured_efforts(remote):
        return _resolve_configured_reasoning(provider, model, remote)
    if _has_reasoning_metadata(remote):
        return _resolve_reasoning(model, provider.base_url, remote)
    if public is None:
        public = (await public_model_metadata()).get(model["id"].casefold(), {})
    public_reasoning = _public_reasoning(provider, public)
    if _has_configured_efforts(model):
        return _resolve_configured_reasoning(provider, model, public_reasoning)
    return _resolve_reasoning(
        model,
        provider.base_url,
        remote,
        public_reasoning,
        _preset_for(provider, model["id"]),
    )


def _resolve_configured_reasoning(
    provider: Any, model: dict[str, Any], advertised: dict[str, Any]
) -> dict[str, Any] | None:
    capability = _resolve_reasoning(model, provider.base_url, advertised)
    supported = reasoning_capability(advertised, base_url=provider.base_url)
    if (
        not capability
        or not supported
        or capability["adapter"] != supported["adapter"]
        or capability["effort_type"] != supported["effort_type"]
        or not supported["efforts"]
        or not capability["efforts"]
    ):
        return capability
    allowed = set(supported["efforts"])
    efforts = [effort for effort in capability["efforts"] if effort in allowed]
    efforts = efforts or supported["efforts"]
    default = capability["default_effort"]
    if default not in efforts:
        default = supported["default_effort"]
    return {
        **capability,
        "efforts": efforts,
        "default_effort": default if default in efforts else None,
    }


async def refresh_model_inputs(providers: list[Any]) -> None:
    """Prime the same discovery cache used by model selection and the harness."""
    missing = [
        provider
        for provider in providers
        if any(
            _configured_inputs(model) is None
            and is_chat_eligible_model(
                model, provider_name=provider.name, provider_api_key=provider.api_key
            )
            for model in provider.get_models()
        )
    ]
    if missing:
        await asyncio.gather(
            public_model_metadata(), *(_discover_provider_models(p) for p in missing)
        )


async def discover_model_metadata(
    models: list[dict[str, Any]], providers: list[Any]
) -> list[dict[str, Any]]:
    """Fill missing limits and capabilities for the visible models."""
    visible: dict[int, dict[str, dict[str, Any]]] = {}
    for model in models:
        visible.setdefault(model["provider_id"], {})[model["model"]] = model

    async def enrich(provider: Any) -> None:
        candidates = visible[provider.id]
        entries = [model for model in provider.get_models() if model["id"] in candidates]
        discovered = {}
        if any(
            _configured_window(model) is None
            or _configured_inputs(model) is None
            or not _has_reasoning_metadata(model)
            or _has_configured_efforts(model)
            for model in entries
        ):
            discovered = await _discover_provider_models(provider)
        for model in entries:
            model_id = model["id"]
            resolved = candidates[model_id]
            remote = discovered.get(model_id, {})
            if _configured_window(model) is None and (window := _configured_window(remote)):
                resolved["context_window"] = window
                resolved["max_input_tokens"] = remote.get("max_input_tokens", window)
            if (
                not resolved["context_window"]
                or not (_configured_inputs(model) or remote.get("input"))
                or (
                    not _has_reasoning_metadata(remote)
                    and (not _has_reasoning_metadata(model) or _has_configured_efforts(model))
                )
            ):
                public = (await public_model_metadata()).get(model_id.casefold(), {})
            else:
                public = {}
            capability = await _reasoning_with_catalog(provider, model, remote, public)
            resolved["input"] = _resolved_inputs(provider, model, remote, public) or ["text"]
            resolved["reasoning"] = capability is not None
            resolved["reasoning_config"] = capability
            if not resolved["context_window"]:
                for field in ("context_window", "max_input_tokens", "max_output_tokens"):
                    if not resolved.get(field) and field in public:
                        resolved[field] = public[field]
                if not resolved.get("max_tokens"):
                    resolved["max_tokens"] = resolved.get("max_output_tokens")

    await asyncio.gather(*(enrich(provider) for provider in providers if provider.id in visible))
    return models
