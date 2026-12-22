"""Unit tests for :mod:`octop.infra.agents.providers.store`."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from octop.config import MossworkConfig
from octop.infra.agents.manager import AgentManager
from octop.infra.agents.providers import KIND_TO_PROTOCOL, ProviderStore
from octop.infra.agents.providers.store import (
    merge_stream_usage_extra,
    resolve_provider_stream_usage,
)
from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import SqlitePool
from octop.infra.db.repos.agents import AgentRow
from octop.infra.db.services import build_shared_services
from octop.infra.utils.paths import PathLayout


@pytest.fixture
def store(tmp_path: Path) -> ProviderStore:
    paths = PathLayout(tmp_path / ".mosswork")
    paths.ensure_root()
    db = SqlitePool(paths.db)
    run_migrations(db)
    services = build_shared_services(db=db, paths=paths, config=MossworkConfig())
    return ProviderStore(
        provider_repo=services.repos.provider_repo,
    )


def _row(
    *,
    agent_id: str = "01AGENT",
    default_model: str | None = None,
) -> AgentRow:
    return AgentRow(
        id=1,
        agent_id=agent_id,
        user_id=1,
        name="bot",
        description=None,
        persona_mbti=None,
        default_model=default_model,
        system_prompt=None,
        enabled=1,
        config_json=None,
        last_state=None,
        last_error=None,
        created_at=0,
        updated_at=0,
    )


def test_resolve_provider_stream_usage_defaults_custom_off() -> None:
    assert resolve_provider_stream_usage(provider_name="mindie-arm") is False
    assert resolve_provider_stream_usage(provider_name="私有化") is False


def test_resolve_provider_stream_usage_keeps_bundled_presets_on() -> None:
    assert resolve_provider_stream_usage(provider_name="openai") is True
    assert resolve_provider_stream_usage(provider_name="DeepSeek") is True


def test_merge_stream_usage_extra_preserves_headers() -> None:
    merged = merge_stream_usage_extra('{"headers": {"X-A": "1"}}', False)
    assert json.loads(merged or "") == {"headers": {"X-A": "1"}, "stream_usage": False}
    assert (
        merge_stream_usage_extra('{"headers": {"X-A": "1"}}', None) == '{"headers": {"X-A": "1"}}'
    )


def test_resolve_provider_stream_usage_extra_json_wins() -> None:
    assert (
        resolve_provider_stream_usage(provider_name="openai", extra={"stream_usage": False})
        is False
    )
    assert (
        resolve_provider_stream_usage(provider_name="mindie", extra={"stream_usage": True}) is True
    )


def test_kind_to_protocol_maps_openai_compatible_kinds() -> None:
    assert KIND_TO_PROTOCOL["openai"] == "openai"
    assert KIND_TO_PROTOCOL["ollama"] == "openai"
    assert KIND_TO_PROTOCOL["anthropic"] == "anthropic"


def test_build_harness_configs_skips_disabled(store: ProviderStore) -> None:
    pid = store._provider_repo.create(
        name="disabled",
        kind="openai",
        base_url="https://api.example.com/v1",
        api_key="sk-test",
    )
    store._provider_repo.update(pid, enabled=False)
    store._provider_repo.create(
        name="enabled",
        kind="openai",
        base_url="https://api.example.com/v1",
        api_key="sk-test",
        models_json=json.dumps([{"id": "m1", "name": "m1"}]),
    )

    providers = store.build_harness_configs()
    assert [p.id for p in providers] == ["enabled"]


def test_build_harness_configs_skips_missing_credentials(store: ProviderStore) -> None:
    store._provider_repo.create(name="no-url", kind="openai", api_key="sk-test")
    store._provider_repo.create(
        name="no-key",
        kind="openai",
        base_url="https://api.example.com/v1",
    )

    assert store.build_harness_configs() == []
    assert store.has_usable_providers() is False


def test_has_usable_providers_requires_enabled_model(store: ProviderStore) -> None:
    store._provider_repo.create(
        name="empty-models",
        kind="openai",
        base_url="https://api.example.com/v1",
        api_key="sk-test",
        models_json=json.dumps([]),
    )
    assert store.has_usable_providers() is False

    store._provider_repo.create(
        name="ready",
        kind="openai",
        base_url="https://api.example.com/v1",
        api_key="sk-test",
        models_json=json.dumps([{"id": "m1", "name": "m1", "enabled": True}]),
    )
    assert store.has_usable_providers() is True


def test_build_harness_configs_disables_stream_usage_for_custom(store: ProviderStore) -> None:
    store._provider_repo.create(
        name="mindie-private",
        kind="openai",
        base_url="http://10.0.0.8:1025/v1",
        api_key="sk-test",
        extra_json=json.dumps({"headers": {"X-Test": "1"}}),
        models_json=json.dumps([{"id": "qwen", "name": "qwen", "enabled": True}]),
    )
    providers = store.build_harness_configs()
    assert providers[0].stream_usage is False
    assert providers[0].headers == {"X-Test": "1"}


def test_build_harness_configs_honors_stream_usage_override(store: ProviderStore) -> None:
    store._provider_repo.create(
        name="mindie-private",
        kind="openai",
        base_url="http://10.0.0.8:1025/v1",
        api_key="sk-test",
        extra_json=json.dumps({"stream_usage": True}),
        models_json=json.dumps([{"id": "qwen", "name": "qwen", "enabled": True}]),
    )
    assert store.build_harness_configs()[0].stream_usage is True


def test_build_harness_configs_maps_kind_to_protocol(store: ProviderStore) -> None:
    store._provider_repo.create(
        name="anthropic",
        kind="anthropic",
        base_url="https://api.anthropic.com",
        api_key="sk-ant",
        models_json=json.dumps([{"id": "claude", "name": "claude"}]),
    )
    providers = store.build_harness_configs()
    assert providers[0].protocol == "anthropic"


def test_build_harness_configs_maps_context_window_to_max_input_tokens(
    store: ProviderStore,
) -> None:
    store._provider_repo.create(
        name="hai",
        kind="openai",
        base_url="https://api.example.com/v1",
        api_key="sk-test",
        models_json=json.dumps(
            [
                {
                    "id": "MiniMax-M2.7",
                    "name": "MiniMax",
                    "enabled": True,
                    "context_window": 1_000_000,
                }
            ]
        ),
    )
    providers = store.build_harness_configs()
    assert providers[0].models[0].max_input_tokens == 1_000_000


def test_resolve_default_model_returns_none_when_stale(store: ProviderStore) -> None:
    store._provider_repo.create(
        name="hai",
        kind="openai",
        base_url="https://api.example.com/v1",
        api_key="sk-test",
        models_json=json.dumps([{"id": "MiniMax-M2.7", "name": "MiniMax", "enabled": True}]),
    )
    ref = store.resolve_explicit_default_model(_row(default_model="openai/gpt-4o"), {})
    assert ref is None


def test_enabled_model_refs_excludes_disabled() -> None:
    from octop.infra.agents.providers.store import enabled_model_refs

    refs = enabled_model_refs(
        "hai",
        [
            {"id": "keep", "enabled": True},
            {"id": "gone", "enabled": False},
            {"id": ""},
        ],
    )
    assert refs == {"hai/keep"}


def test_clear_stale_pins_for_provider(tmp_path: Path) -> None:
    from octop.infra.agents.providers.store import clear_stale_pins_for_provider

    paths = PathLayout(tmp_path / ".mosswork")
    paths.ensure_root()
    db = SqlitePool(paths.db)
    run_migrations(db)
    services = build_shared_services(db=db, paths=paths, config=MossworkConfig())
    agent_repo = services.repos.agent_repo
    settings_repo = services.repos.settings_repo
    agent_repo.create(
        agent_id="01KEEP",
        user_id=None,
        name="keep",
        default_model="hai/still-there",
    )
    agent_repo.create(
        agent_id="01STALE",
        user_id=None,
        name="stale",
        default_model="hai/deleted",
    )
    agent_repo.create(
        agent_id="01OTHER",
        user_id=None,
        name="other",
        default_model="other/m",
    )
    settings_repo.set_active_model("hai", "deleted")

    cleared = clear_stale_pins_for_provider(
        agent_repo=agent_repo,
        settings_repo=settings_repo,
        provider_name="hai",
        models=[{"id": "still-there", "enabled": True}],
    )
    assert cleared == ["01STALE"]
    assert agent_repo.get("01KEEP").default_model == "hai/still-there"
    assert agent_repo.get("01STALE").default_model is None
    assert agent_repo.get("01OTHER").default_model == "other/m"
    assert settings_repo.get_active_model() == ("", "")


def test_resolve_default_model_auto_returns_none(store: ProviderStore) -> None:
    store._provider_repo.create(
        name="hai",
        kind="openai",
        base_url="https://api.example.com/v1",
        api_key="sk-test",
        models_json=json.dumps([{"id": "MiniMax-M2.7", "name": "MiniMax", "enabled": True}]),
    )
    ref = store.resolve_explicit_default_model(_row(default_model=None), {})
    assert ref is None


def test_resolve_default_model_returns_explicit_ref_when_usable(store: ProviderStore) -> None:
    store._provider_repo.create(
        name="hai",
        kind="openai",
        base_url="https://api.example.com/v1",
        api_key="sk-test",
        models_json=json.dumps([{"id": "MiniMax-M2.7", "name": "MiniMax", "enabled": True}]),
    )
    ref = store.resolve_explicit_default_model(
        _row(default_model="hai/MiniMax-M2.7"),
        {},
    )
    assert ref == "hai/MiniMax-M2.7"


def test_manager_exposes_provider_store(tmp_path: Path) -> None:
    paths = PathLayout(tmp_path / ".mosswork")
    paths.ensure_root()
    db = SqlitePool(paths.db)
    run_migrations(db)
    services = build_shared_services(db=db, paths=paths, config=MossworkConfig())
    manager = AgentManager(repos=services.repos, paths=services.paths)
    assert isinstance(manager.providers, ProviderStore)


def test_build_harness_configs_infers_vision_from_model_id(store: ProviderStore) -> None:
    store._provider_repo.create(
        name="p",
        kind="openai",
        base_url="https://api.example.com/v1",
        api_key="sk-test",
        models_json=json.dumps(
            [
                {"id": "gpt-4o", "name": "GPT-4o", "enabled": True, "input": ["text"]},
                {"id": "deepseek-chat", "name": "DeepSeek", "enabled": True, "input": ["text"]},
            ]
        ),
    )
    models = store.build_harness_configs()[0].models
    gpt4o = next(m for m in models if m.id == "gpt-4o")
    deepseek = next(m for m in models if m.id == "deepseek-chat")
    assert "image" in gpt4o.input
    assert deepseek.input == ["text"]


async def test_public_catalog_applies_to_runtime(store: ProviderStore, monkeypatch) -> None:
    from unittest.mock import AsyncMock

    from octop.infra.agents.providers import resolved
    from octop.infra.agents.providers.reasoning import reasoning_request_parameters

    monkeypatch.setattr(
        resolved, "fetch_openai_compatible_models", AsyncMock(return_value={"models": []})
    )
    catalog = {
        "multimodal": {
            "input": ["text", "image", "audio"],
            "openrouter": {
                "id": "openai/multimodal",
                "supported_parameters": ["reasoning", "reasoning_effort"],
                "reasoning": {
                    "supported_efforts": ["none", "low", "medium", "high"],
                    "default_effort": "medium",
                },
            },
        },
        "other-model": {"input": ["text", "image"]},
    }
    monkeypatch.setattr(resolved, "public_model_metadata", AsyncMock(return_value=catalog))
    monkeypatch.setattr(resolved, "cached_public_model_metadata", lambda: catalog)
    for name, base_url in (
        ("one", "https://one.example.com/v1"),
        ("two", "https://two.example.com/v1"),
    ):
        model = {"id": "multimodal", "input": ["text"]}
        if name == "one":
            model["reasoning_config"] = {
                "adapter": "openai_reasoning_effort",
                "efforts": ["minimal", "medium", "high"],
                "default_effort": "minimal",
            }
        store._provider_repo.create(
            name=name,
            kind="openai",
            base_url=base_url,
            api_key="sk-test",
            models_json=json.dumps(
                [
                    model,
                    {"id": "other-model", "input": ["text"], "input_override": True},
                ]
            ),
        )

    for config in await store.load_harness_configs():
        assert config.models[0].input == ["audio", "image", "text"]
        assert config.models[1].input == ["text"]
        ref = f"{config.id}/multimodal"
        assert store.is_model_ref_multimodal(ref)
        capability = await store.get_model_reasoning_capability(ref)
        assert capability is not None and capability["default_effort"] == "medium"
        assert "minimal" not in capability["efforts"]
        assert reasoning_request_parameters(capability, mode="enabled", effort="minimal") == {
            "model_fields": {"reasoning_effort": "medium"}
        }
        assert reasoning_request_parameters(capability, mode="enabled", effort="high") == {
            "model_fields": {"reasoning_effort": "high"}
        }

    providers = list(store.iter_usable_rows())
    models = await resolved.discover_model_metadata(
        resolved.list_resolved_models(providers), providers
    )
    edited_model = next(
        item for item in models if item["provider_name"] == "one" and item["model"] == "multimodal"
    )
    assert edited_model["reasoning_config"]["efforts"] == ["medium", "high"]


@pytest.mark.parametrize(
    ("model_ref", "expected"),
    [
        ("p/text-only", "p/vision"),
        ("p/vision", "p/vision"),
        (None, "p/vision"),
    ],
)
def test_resolve_model_for_multimodal_turn(
    store: ProviderStore, model_ref: str | None, expected: str
) -> None:
    store._provider_repo.create(
        name="p",
        kind="openai",
        base_url="https://api.example.com/v1",
        api_key="sk-test",
        models_json=json.dumps(
            [
                {"id": "text-only", "name": "text", "enabled": True, "input": ["text"]},
                {"id": "vision", "name": "vision", "enabled": True, "input": ["text", "image"]},
            ]
        ),
    )
    resolved = store.resolve_model_for_multimodal_turn(model_ref, needs_multimodal=True)
    assert resolved == expected


def test_resolve_first_model_ref_returns_first_enabled_model(store: ProviderStore) -> None:
    store._provider_repo.create(
        name="p1",
        kind="openai",
        base_url="https://api.example.com/v1",
        api_key="sk-test",
        models_json=json.dumps(
            [
                {"id": "disabled", "name": "disabled", "enabled": False},
                {"id": "ready", "name": "ready", "enabled": True},
            ]
        ),
    )
    store._provider_repo.create(
        name="p2",
        kind="openai",
        base_url="https://api.example.com/v1",
        api_key="sk-test",
        models_json=json.dumps([{"id": "other", "name": "other", "enabled": True}]),
    )

    assert store.resolve_first_model_ref() == "p1/ready"


def test_resolve_multimodal_model_ref_prefers_inferred_vision_model(store: ProviderStore) -> None:
    store._provider_repo.create(
        name="p",
        kind="openai",
        base_url="https://api.example.com/v1",
        api_key="sk-test",
        models_json=json.dumps(
            [
                {"id": "text-only", "name": "text", "enabled": True, "input": ["text"]},
                {"id": "gpt-4o", "name": "GPT-4o", "enabled": True, "input": ["text"]},
            ]
        ),
    )
    assert store.resolve_multimodal_model_ref() == "p/gpt-4o"
