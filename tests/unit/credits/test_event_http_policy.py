"""Role-neutral agent endpoints reach the route's own authorization checks."""

from __future__ import annotations

from octop.infra.credits.guards import runtime_http_denied

_ROLE = "external_event_user"


def test_event_user_can_mark_own_agent_read_and_rebind_session() -> None:
    assert not runtime_http_denied(_ROLE, "/api/agents/agt_1/read", "POST")
    assert not runtime_http_denied(_ROLE, "/api/agents/agt_1/session", "PATCH")


def test_event_user_chat_and_own_thread_routes_stay_open() -> None:
    assert not runtime_http_denied(_ROLE, "/api/agents/agt_1/threads", "GET")
    assert not runtime_http_denied(_ROLE, "/api/agents/agt_1/threads/thr_1/read", "POST")
    assert not runtime_http_denied(_ROLE, "/api/agents/agt_1/chat", "POST")


def test_other_roles_can_write_their_agent_session() -> None:
    assert not runtime_http_denied("user", "/api/agents/agt_1/read", "POST")
    assert not runtime_http_denied("admin", "/api/agents/agt_1/session", "PATCH")


def test_isolated_workspace_access_is_independent_of_registration(monkeypatch) -> None:
    workspace = "/api/agents/agt_1/workspace/tree"
    monkeypatch.delenv("MOSSWORK_AGENT_ISOLATION", raising=False)
    assert runtime_http_denied("user", workspace, promo_registered=True)
    monkeypatch.setenv("MOSSWORK_AGENT_ISOLATION", "docker")
    for registered in (False, True):
        assert not runtime_http_denied("user", workspace, promo_registered=registered)
        assert runtime_http_denied("user", "/api/filesystem/dirs", promo_registered=registered)
