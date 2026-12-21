from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from tests.unit.users.test_employee_resources import resources as resources
from tests.unit.users.test_employee_resources import save, selection
from tests.unit.users.test_managed_resource_sync import managed

from octop.api.deps import current_user, get_server
from octop.api.routers import users
from octop.infra.agents.middleware.expert_access import ExpertAccessMiddleware
from octop.infra.errors import MossworkError
from octop.infra.users.capabilities import CAPABILITIES, SEARCH_CAPABILITY, TOOL_CAPABILITIES
from octop.infra.users.identity import User


@pytest.mark.asyncio
async def test_capabilities_are_independent_grants_and_revocation_blocks_server_tools(resources):
    e = resources
    uid, aid, _ = await managed(e)
    catalog = await e.service.catalog()
    records = {s["id"]: s for s in catalog["skills"]}
    assert set(CAPABILITIES) <= records.keys()
    assert all(records[cap]["expert_ids"] == [] for cap in CAPABILITIES)
    assert not await e.service.granted_capabilities(uid)
    assert not (set(CAPABILITIES) & set(catalog["defaults"]))
    pool = e.service.repo.pool("A")
    e.service.repo.save_pool(
        "A",
        pool["expert_ids"],
        [*pool["skill_ids"], *CAPABILITIES],
        pool["revision"],
        e.service.access.repo.source()["revision"],
        "administrator",
    )
    guard = ExpertAccessMiddleware(e.services, aid, lambda: e.service)
    for capability, item in CAPABILITIES.items():
        await save(e, [selection(e, uid, ["source"], [capability])])
        await e.service.prepare(aid)
        assert await e.service.granted_capabilities(uid) == {capability}
        assert not await e.service.granted_capabilities(e.employees[1])
        snapshot = await e.service.snapshot(uid, aid)
        assert f"skills/{item[1]}/SKILL.md" in snapshot["uploads"]
        for tool_name, required in TOOL_CAPABILITIES.items():
            handler = AsyncMock()
            request = SimpleNamespace(tool_call={"name": tool_name, "args": {}})
            if required == capability:
                await guard.awrap_tool_call(request, handler)
                handler.assert_awaited_once()
            else:
                with pytest.raises(MossworkError, match="company_capability_not_assigned"):
                    await guard.awrap_tool_call(request, handler)
                handler.assert_not_awaited()
    await save(e, [selection(e, uid, ["source"], [])])
    await e.service.prepare(aid)
    assert not await e.service.granted_capabilities(uid)
    assert await e.service.granted_capabilities(e.admin) == set(CAPABILITIES)


@pytest.mark.asyncio
async def test_capability_catalog_does_not_require_expert_source(resources):
    e = resources
    with e.services.db.transaction() as conn:
        conn.execute(
            "UPDATE expert_assignment_source SET source_user_id=NULL, revision=revision+1 WHERE id=1"
        )

    catalog = await e.service.catalog()
    assert catalog["experts"] == []
    assert set(CAPABILITIES) <= {item["id"] for item in catalog["skills"]}

    await e.service.save_defaults(
        e.admin,
        {
            "skill_ids": ["capability:web_search"],
            "expected_source_revision": e.service.access.repo.source()["revision"],
        },
    )
    assert await e.service.granted_capabilities(e.employees[0]) == {"capability:web_search"}


@pytest.mark.asyncio
async def test_employee_can_receive_platform_capability_without_department_skill_pool(resources):
    e = resources
    uid, _, _ = await managed(e)

    await save(e, [selection(e, uid, ["source"], ["capability:web_search"])])

    assert e.service.state(uid)["skill_ids"] == ["capability:web_search"]


@pytest.mark.asyncio
async def test_user_editor_grants_and_revokes_without_organization_or_expert_source(
    resources, monkeypatch
):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    e = resources
    uid, other = e.employees
    e.server.communication = None
    e.server.employee_resources = e.service
    e.server.user_manager = SimpleNamespace(get_row=e.services.user_repo.get)
    monkeypatch.setattr(users, "_row_to_dict", lambda row, *_: {"id": row.id})
    with e.services.db.transaction() as conn:
        conn.execute("UPDATE expert_assignment_source SET source_user_id=NULL WHERE id=1")
    e.services.agent_repo.create(agent_id="personal", user_id=uid, name="Personal agent")
    guard = ExpertAccessMiddleware(e.services, "personal", lambda: e.service)
    tool_call = SimpleNamespace(tool_call={"name": "parallel_search_web_search"})
    handler = AsyncMock(return_value="search result")

    app = FastAPI()
    app.include_router(users.router, prefix="/api/users")
    app.dependency_overrides[get_server] = lambda: e.server
    app.dependency_overrides[current_user] = lambda: User(e.admin, "administrator", "admin", None)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        path = f"/api/users/{uid}"
        response = await client.get(f"{path}/capabilities")
        assert response.status_code == 200
        original = response.json()
        assert original["skill_ids"] == []
        assert {item["id"] for item in original["items"]} == set(CAPABILITIES)

        grant = {"skill_ids": [SEARCH_CAPABILITY], "expected_revision": original["revision"]}
        assert (await client.patch(path, json={"capability_access": grant})).status_code == 200
        assert e.service.state(uid)["mode"] == "legacy"
        assert e.service.repo.scope(uid) is None
        assert await e.service.granted_capabilities(other) == set()
        assert await guard.awrap_tool_call(tool_call, handler) == "search result"

        e.server.communication = SimpleNamespace(enabled=True, resource_membership=AsyncMock())
        for department, revision in (("A", 0), ("B", 1)):
            e.server.communication.resource_membership.return_value = {
                "department_id": department,
                "revision": revision,
                "enabled": True,
            }
            await e.service.synchronize(uid)
        e.server.communication = None
        assert await e.service.granted_capabilities(uid) == {SEARCH_CAPABILITY}

        updated = (await client.get(f"{path}/capabilities")).json()
        revoke = {"skill_ids": [], "expected_revision": updated["revision"]}
        assert (await client.patch(path, json={"capability_access": revoke})).status_code == 200
        with pytest.raises(MossworkError, match="company_capability_not_assigned"):
            await guard.awrap_tool_call(tool_call, handler)


@pytest.mark.asyncio
async def test_voice_controls_enforce_separate_stt_and_tts_grants(resources, monkeypatch):
    import httpx

    from octop.api.routers import voice
    from octop.infra.users.capabilities import STT_CAPABILITY, TTS_CAPABILITY

    e = resources
    uid, _, app = await managed(e)
    e.server.employee_resources = e.service
    app.include_router(voice.router, prefix="/api/voice")
    transcribe = AsyncMock(return_value=SimpleNamespace(text="recognized", confidence=1))

    async def synthesize(*args, **kwargs):
        yield b"speech"

    monkeypatch.setattr(
        voice,
        "_voice_manager",
        lambda server: SimpleNamespace(
            get_active=lambda: {"stt": "configured", "tts": "configured"},
            transcribe=transcribe,
            synthesize=synthesize,
            media_type=lambda provider: "audio/mpeg",
        ),
    )
    pool = e.service.repo.pool("A")
    e.service.repo.save_pool(
        "A",
        pool["expert_ids"],
        [STT_CAPABILITY, TTS_CAPABILITY],
        pool["revision"],
        e.service.access.repo.source()["revision"],
        "administrator",
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        active = (await client.get("/api/voice/active")).json()
        assert active["stt_allowed"] is False and active["tts_allowed"] is False
        assert (
            await client.post(
                "/api/voice/stt", files={"audio": ("audio.wav", b"audio", "audio/wav")}
            )
        ).status_code == 403
        assert (await client.post("/api/voice/tts", json={"text": "hello"})).status_code == 403
        transcribe.assert_not_awaited()
        await save(e, [selection(e, uid, ["source"], [STT_CAPABILITY])])
        assert (
            await client.post(
                "/api/voice/stt", files={"audio": ("audio.wav", b"audio", "audio/wav")}
            )
        ).status_code == 200
        assert (await client.post("/api/voice/tts", json={"text": "hello"})).status_code == 403
        await save(e, [selection(e, uid, ["source"], [TTS_CAPABILITY])])
        assert (
            await client.post(
                "/api/voice/stt", files={"audio": ("audio.wav", b"audio", "audio/wav")}
            )
        ).status_code == 403
        response = await client.post("/api/voice/tts", json={"text": "hello"})
        assert response.status_code == 200 and response.content == b"speech"
