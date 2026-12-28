from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from tests.unit.users.test_employee_resources import prepare, save, selection
from tests.unit.users.test_employee_resources import resources as resources
from tests.unit.users.test_managed_resource_sync import configure_desktop_model, managed

from octop.api.deps import current_user, get_server
from octop.api.routers import users
from octop.infra.agents.middleware.expert_access import ExpertAccessMiddleware
from octop.infra.errors import MossworkError
from octop.infra.users.capabilities import CAPABILITIES, SEARCH_CAPABILITY, TOOL_CAPABILITIES
from octop.infra.users.identity import User


@pytest.mark.asyncio
async def test_legacy_event_expert_can_use_priced_image_only_with_grant(resources, monkeypatch):
    from langchain_core.messages import ToolMessage
    from tests.unit.credits.test_plugin_pricing import price

    from octop.infra.agents.middleware import external_event_tools
    from octop.infra.company_runtime.service import CompanyRuntimeService
    from octop.infra.credits import billing
    from octop.infra.users.capabilities import IMAGE_CAPABILITY

    e = resources
    uid, other = e.employees
    with e.pool.transaction() as conn:
        conn.execute("UPDATE users SET role='external_event_user' WHERE id=?", (uid,))
    e.services.agent_repo.create(agent_id="personal", user_id=uid, name="Personal agent")
    e.add_agent("personal")
    e.server.employee_resources = e.service
    configure_desktop_model(e, uid, "personal")
    billing.upsert_pricing(
        e.pool,
        model_ref="test/chat",
        actor_id=e.admin,
        effective_from=1,
        enabled=True,
        input_micro=1_000_000,
        output_micro=1_000_000,
        cache_read_micro=0,
        cache_write_micro=0,
    )
    desktop = CompanyRuntimeService(e.server, {"owner_user_id": uid, "device_id": "device0"})
    await e.service.synchronize(uid)
    e.service.repo.save_pool("A", [], list(CAPABILITIES), 0, 1, "administrator")
    billing.manual_adjust(
        e.pool, user_id=uid, delta_micro=3_000_000, valid_days=1, reason="test image", actor="qa"
    )
    price(e.pool, e.admin, "plugin:image", 1, 2_200_000)
    guard = ExpertAccessMiddleware(e.services, "personal", lambda: e.service)
    monkeypatch.setattr(external_event_tools, "get_config", lambda: {"configurable": {}})
    web = external_event_tools.ExternalEventToolMiddleware(
        e.pool, lambda: e.services.agent_repo.get("personal"), lambda: None, None
    )
    request = SimpleNamespace(tool_call={"name": "generate_image", "args": {}, "id": "image"})
    generate = AsyncMock(return_value=ToolMessage(content="done", tool_call_id="image"))

    async def invoke(req):
        return await web.awrap_tool_call(req, generate)

    async def visible_tools():
        model = SimpleNamespace(
            tools=[SimpleNamespace(name="generate_image")],
            override=lambda **kw: SimpleNamespace(**kw),
        )

        async def inspect(req):
            return [tool.name for tool in req.tools]

        return await guard.awrap_model_call(model, lambda req: web.awrap_model_call(req, inspect))

    assert await visible_tools() == []
    with pytest.raises(MossworkError, match="company_capability_not_assigned"):
        await guard.awrap_tool_call(request, invoke)
    generate.assert_not_awaited()
    grant = {**selection(e, uid, skills=list(CAPABILITIES)), "mode": "legacy"}
    await save(e, [grant])
    assert e.service.state(uid)["mode"] == "legacy"
    assert not e.service.state(uid)["expert_ids"]
    assert not await e.service.granted_capabilities(other)
    granted = await e.service.granted_capabilities(uid)
    assert granted == set(CAPABILITIES)
    assert await visible_tools() == ["generate_image"]
    snapshot = await desktop.expert("personal")
    assert snapshot["capabilities"]["image_generation"]
    assert not snapshot["capabilities"]["video_generation"]
    assert snapshot["models"] == ["test/chat"]
    for _ in range(2):
        assert (await guard.awrap_tool_call(request, invoke)).content == "done"
    generate.assert_awaited_once()
    assert billing.wallet_summary(e.pool, uid)["available_micro_cny"] == 800_000
    with e.pool.connect() as conn:
        rows = conn.execute("SELECT * FROM credit_ledger WHERE kind='consume'").fetchall()
    assert len(rows) == 1 and rows[0]["model_ref"] == "plugin:image"
    assert rows[0]["delta_micro_cny"] == -2_200_000
    await save(e, [{**selection(e, uid, skills=[]), "mode": "legacy"}])
    assert IMAGE_CAPABILITY not in await e.service.granted_capabilities(uid)
    assert await visible_tools() == []
    assert not (await desktop.expert("personal"))["capabilities"]["image_generation"]
    with pytest.raises(MossworkError, match="company_capability_not_assigned"):
        await guard.awrap_tool_call(request, invoke)


@pytest.mark.asyncio
async def test_legacy_grants_do_not_enable_managed_experts_or_packages(resources, monkeypatch):
    e = resources
    await prepare(e)
    first, second = e.employees
    grant = {**selection(e, first, skills=[SEARCH_CAPABILITY]), "mode": "legacy"}
    for invalid in (selection(e, second, ["source"]), selection(e, second, skills=[e.extra])):
        with pytest.raises(MossworkError, match="invalid_expert_assignment"):
            await save(e, [grant, {**invalid, "mode": "legacy"}])
        assert e.service.state(first)["skill_ids"] == []
    await save(e, [grant, selection(e, second, ["source"], [e.extra])])
    assert e.service.state(first)["mode"] == "legacy"
    assert e.service.state(second)["mode"] == "assigned_only"
    assert e.service.state(second)["skill_ids"] == [e.extra]
    with pytest.raises(MossworkError, match="policy_revision_conflict"):
        await save(e, [grant])
    cancel = AsyncMock()
    monkeypatch.setattr(e.service, "cancel_streams", cancel)
    unchanged = {**selection(e, first, skills=[SEARCH_CAPABILITY]), "mode": "legacy"}
    await save(e, [unchanged, selection(e, second, ["source"], [e.extra, SEARCH_CAPABILITY])])
    cancel.assert_awaited_once_with([second])
    assert e.service.state(first)["revision"] == unchanged["expected_revision"]


@pytest.mark.asyncio
async def test_legacy_capability_survives_config_sync_and_expert_only_save(resources):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from octop.api.routers import client_config, expert_assignments

    e = resources
    await prepare(e)
    uid = e.employees[0]
    e.server.employee_resources = e.service
    e.services.agent_repo.create(agent_id="personal", user_id=uid, name="Personal")
    e.add_agent("personal")
    e.server.app_runtime.agent_registry.get_row = e.services.agent_repo.get
    with e.pool.transaction() as conn:
        conn.execute("UPDATE users SET role='external_event_user' WHERE id=?", (uid,))
    app = FastAPI()
    root = "/api/admin/expert-assignments"
    app.include_router(expert_assignments.router, prefix=root)
    app.include_router(client_config.router, prefix="/api")
    app.dependency_overrides[get_server] = lambda: e.server
    admin = User(e.admin, "administrator", "admin", None)
    employee = User(uid, "employee-0", "external_event_user", None, permissions=[])
    app.dependency_overrides[current_user] = lambda: employee
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        before = (await client.get("/api/client-config/status")).json()
        app.dependency_overrides[current_user] = lambda: admin
        path = f"{root}/users/{uid}"
        source = e.service.access.repo.source()["revision"]
        grant = {**selection(e, uid, skills=[SEARCH_CAPABILITY]), "mode": "legacy"}
        response = await client.put(
            f"{root}/employees", json={"employees": [grant], "expected_source_revision": source}
        )
        assert response.status_code == 200, response.text
        state = (await client.get(path)).json()
        assert state["mode"] == "legacy" and state["skill_ids"] == [SEARCH_CAPABILITY]
        app.dependency_overrides[current_user] = lambda: employee
        applied = await client.post("/api/client-config/apply")
        assert applied.status_code == 200, applied.text
        assert applied.json()["revision"] != before["revision"]
        assert applied.json()["expert_access_mode"] == "legacy"
        assert not applied.json()["resource_update_pending"]
        await e.service.authorize(uid, "personal", prepared=True)
        assert await e.service.has_capability(uid, SEARCH_CAPABILITY)

        app.dependency_overrides[current_user] = lambda: admin
        await save(e, [selection(e, uid, ["source"], [e.extra, SEARCH_CAPABILITY])])
        result = await client.put(
            path,
            json={
                "mode": "legacy",
                "expert_ids": [],
                "expected_revision": e.service.state(uid)["revision"],
                "expected_source_revision": source,
            },
        )
        assert result.status_code == 200, result.text
        assert (await client.get(path)).json()["skill_ids"] == [SEARCH_CAPABILITY]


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
            routing=lambda: {"stt": "configured", "tts": "configured", "enabled": True},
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
