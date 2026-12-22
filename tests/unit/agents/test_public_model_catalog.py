from __future__ import annotations

import asyncio

import httpx
import pytest

from octop.infra.agents.providers import public_catalog


async def test_catalog_matches_canonical_ids_and_caches_last_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests: dict[str, int] = {}
    real_client = httpx.AsyncClient

    async def respond(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        requests[url] = requests.get(url, 0) + 1
        assert "authorization" not in request.headers
        if requests[url] > 1:
            return httpx.Response(503)
        await asyncio.sleep(0)
        if url == "https://openrouter.ai/api/v1/models":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "openai/router-model",
                            "architecture": {"input_modalities": ["text", "image"]},
                        },
                        {"id": "third/shared", "context_length": 42_000},
                    ]
                },
            )
        assert url == "https://models.dev/models.json?type=all"
        return httpx.Response(
            200,
            json={
                "vendor/Unique": {
                    "limit": {"context": 1_000_000, "input": 872_000},
                    "modalities": {"input": ["text", "image", "audio"]},
                    "reasoning": False,
                },
                "vendor/capability-only": {"reasoning": True},
                "vendor/shared": {"limit": {"context": 32_000}},
                "another/shared": {"limit": {"context": 64_000}},
                "vendor/unknown": {},
            },
        )

    monkeypatch.setattr(public_catalog, "_catalog", {})
    monkeypatch.setattr(public_catalog, "_sources", {})
    monkeypatch.setattr(public_catalog, "_refresh_lock", asyncio.Lock())
    monkeypatch.setattr(
        public_catalog.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(respond), **kwargs),
    )

    limits, concurrent = await asyncio.gather(
        public_catalog.public_model_metadata(), public_catalog.public_model_metadata()
    )
    assert sorted(requests.values()) == [1, 1]
    assert limits == concurrent
    assert (
        limits["unique"]
        == limits["vendor/unique"]
        == {
            "context_window": 1_000_000,
            "max_input_tokens": 872_000,
            "input": ["text", "image", "audio"],
            "reasoning": False,
        }
    )
    assert limits["vendor/shared"]["context_window"] == 32_000
    assert limits["another/shared"]["context_window"] == 64_000
    assert "shared" not in limits and "unknown" not in limits
    assert limits["capability-only"] == {"reasoning": True}
    assert limits["router-model"]["input"] == ["text", "image"]

    for url, (_, metadata) in public_catalog._sources.items():
        public_catalog._sources[url] = (0.0, metadata)
    assert await public_catalog.public_model_metadata() == limits
    assert await public_catalog.public_model_metadata() == limits
    assert sorted(requests.values()) == [2, 2]
