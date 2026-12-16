from __future__ import annotations

import asyncio

import httpx
import pytest

from octop.infra.agents.providers import public_catalog


async def test_catalog_matches_canonical_ids_and_caches_last_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests = 0
    real_client = httpx.AsyncClient

    async def respond(request: httpx.Request) -> httpx.Response:
        nonlocal requests
        requests += 1
        assert request.url == httpx.URL("https://models.dev/models.json?type=all")
        assert "authorization" not in request.headers
        if requests > 1:
            return httpx.Response(503)
        await asyncio.sleep(0)
        return httpx.Response(
            200,
            json={
                "vendor/Unique": {"limit": {"context": 1_000_000, "input": 872_000}},
                "vendor/shared": {"limit": {"context": 32_000}},
                "another/shared": {"limit": {"context": 64_000}},
                "vendor/unknown": {},
            },
        )

    monkeypatch.setattr(public_catalog, "_catalog", {})
    monkeypatch.setattr(public_catalog, "_refresh_at", 0.0)
    monkeypatch.setattr(public_catalog, "_refresh_lock", asyncio.Lock())
    monkeypatch.setattr(
        public_catalog.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(respond), **kwargs),
    )

    limits, concurrent = await asyncio.gather(
        public_catalog.public_model_limits(), public_catalog.public_model_limits()
    )
    assert requests == 1
    assert limits == concurrent
    assert (
        limits["unique"]
        == limits["vendor/unique"]
        == {
            "context_window": 1_000_000,
            "max_input_tokens": 872_000,
        }
    )
    assert limits["vendor/shared"]["context_window"] == 32_000
    assert limits["another/shared"]["context_window"] == 64_000
    assert "shared" not in limits and "unknown" not in limits

    monkeypatch.setattr(public_catalog, "_refresh_at", 0.0)
    assert await public_catalog.public_model_limits() == limits
    assert await public_catalog.public_model_limits() == limits
    assert requests == 2
