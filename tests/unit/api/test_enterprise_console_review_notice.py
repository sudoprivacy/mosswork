"""Identity batch endpoint and welcome review-notice forwarding for the console bridge."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import octop.infra.skills  # noqa: F401  (import order: breaks a package-level cycle for runtime)
from octop.api.deps import current_user, get_server
from octop.api.enterprise_console import chat, runtime

SECRET = "unit-test-runtime-secret-0123456789"


def _runtime_app(user_repo) -> FastAPI:
    server = SimpleNamespace(services=SimpleNamespace(user_repo=user_repo))
    app = FastAPI()
    app.include_router(runtime.router)
    app.dependency_overrides[get_server] = lambda: server
    return app


@pytest.fixture
def runtime_secret(monkeypatch):
    monkeypatch.setenv("MOSSWORK_ENTERPRISE_RUNTIME_SECRET", SECRET)
    return {"Authorization": "Bearer " + SECRET}


def test_identities_batches_lookup_and_skips_disabled(runtime_secret):
    rows = {
        1: SimpleNamespace(id=1, disabled=False, display_name="管理员", username="admin"),
        2: SimpleNamespace(id=2, disabled=True, display_name="停用者", username="gone"),
    }
    user_repo = Mock()
    user_repo.get.side_effect = lambda uid: rows.get(uid)
    app = _runtime_app(user_repo)
    with TestClient(app) as client:
        response = client.post(
            "/internal/enterprise/identities",
            headers=runtime_secret,
            json={"user_ids": [1, 2, 3]},
        )
    assert response.status_code == 200
    assert response.json() == {"items": [{"id": 1, "name": "管理员"}]}


def test_identities_rejects_unauthenticated_calls():
    app = _runtime_app(Mock())
    with TestClient(app) as client:
        response = client.post("/internal/enterprise/identities", json={"user_ids": [1]})
    assert response.status_code == 403


def test_user_search_exact_names(runtime_secret):
    rows = [
        SimpleNamespace(id=2, disabled=False, display_name="员工", username="emp2"),
        SimpleNamespace(id=3, disabled=False, display_name=None, username="员工"),
    ]
    user_repo = Mock()
    user_repo.search_by_exact_name.side_effect = lambda query: rows if query == "员工" else []
    app = _runtime_app(user_repo)
    with TestClient(app) as client:
        response = client.post(
            "/internal/enterprise/user-search",
            headers=runtime_secret,
            json={"query": "员工"},
        )
        missing = client.post(
            "/internal/enterprise/user-search",
            headers=runtime_secret,
            json={"query": "nobody"},
        )
        unauthenticated = client.post("/internal/enterprise/user-search", json={"query": "员工"})
    assert response.status_code == 200
    assert response.json() == {
        "items": [{"id": 2, "name": "员工"}, {"id": 3, "name": "员工"}]
    }
    assert user_repo.search_by_exact_name.call_args_list == [
        (("员工",),),
        (("nobody",),),
    ]
    assert missing.status_code == 200
    assert missing.json() == {"items": []}
    assert unauthenticated.status_code == 403


def _chat_app(monkeypatch, catalog, notice) -> tuple[FastAPI, list[str]]:
    actions: list[str] = []

    async def fake_forward(action, user, **payload):
        actions.append(action)
        if action == "catalog":
            return {"agents": catalog}
        if action == "review-notice":
            if isinstance(notice, Exception):
                raise notice
            return notice
        raise AssertionError(action)

    monkeypatch.setattr(chat, "forward", fake_forward)
    user = SimpleNamespace(id=7)
    app = FastAPI()
    app.include_router(chat.router)
    app.dependency_overrides[current_user] = lambda: user
    return app, actions


def _enterprise_agent() -> list[dict]:
    return [
        {
            "id": 3,
            "name": "预算",
            "description": "查询预算",
            "model": "m/demo",
            "can_run": True,
        }
    ]


def test_welcome_forwards_enterprise_review_notice(monkeypatch):
    notice = {
        "enabled": True,
        "notice": {"zh": "告知", "en": "notice"},
        "effective_at": "2027-01-01T00:00:00+08:00",
        "earliest_from": "2026-12-01T00:00:00+08:00",
        "contact": "合规部",
    }
    app, actions = _chat_app(monkeypatch, _enterprise_agent(), notice)
    with TestClient(app) as client:
        response = client.get("/api/agents/enterprise-3/chat/welcome")
    assert response.status_code == 200
    body = response.json()
    assert body["review_notice"] == notice
    assert actions == ["catalog", "review-notice"]


def test_welcome_survives_notice_outage(monkeypatch):
    from fastapi import HTTPException

    app, actions = _chat_app(monkeypatch, _enterprise_agent(), HTTPException(503))
    with TestClient(app) as client:
        response = client.get("/api/agents/enterprise-3/chat/welcome")
    assert response.status_code == 200
    assert "review_notice" not in response.json()
    assert response.json()["welcome_message"]["zh"] == "查询预算"
