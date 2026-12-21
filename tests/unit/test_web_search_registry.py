from __future__ import annotations

import pytest
from moss_harness.builtin.tools.web_search._registry import load_web_search_tools
from moss_harness.middleware.conversation_mode import ASK_READ_TOOLS


@pytest.fixture(autouse=True)
def clear_search_env(monkeypatch):
    for name in (
        "TAVILY_API_KEY",
        "BRAVE_API_KEY",
        "GOOGLE_API_KEY",
        "GOOGLE_CSE_ID",
        "MOONSHOT_API_KEY",
        "PARALLEL_API_KEY",
    ):
        monkeypatch.delenv(name, raising=False)


def test_auto_uses_parallel_when_no_provider_credentials(monkeypatch):
    monkeypatch.setenv("PARALLEL_API_KEY", " ")
    tools = load_web_search_tools("auto")

    assert [tool.name for tool in tools] == ["parallel_search_web_search"]
    assert tools[0].name in ASK_READ_TOOLS


def test_auto_prefers_configured_provider_over_anonymous_parallel(monkeypatch):
    monkeypatch.setenv("TAVILY_API_KEY", "test-key")

    tools = load_web_search_tools("auto")

    assert [tool.name for tool in tools] == ["tavily_search"]


def test_auto_includes_parallel_key_alongside_other_configured_providers(monkeypatch):
    monkeypatch.setenv("PARALLEL_API_KEY", "parallel-test-key")
    monkeypatch.setenv("TAVILY_API_KEY", "tavily-test-key")

    assert [tool.name for tool in load_web_search_tools("auto")] == [
        "tavily_search",
        "parallel_search_web_search",
    ]
    assert load_web_search_tools(False) == []
