"""tests/integration/test_credentials_api.py — credential vault API coverage.

Plan §12.1/§12.2: owner-type create rights, visibility isolation, template
listing by permission, secret-free responses, binding rules and the
department-source fail-closed branch (SQLite env has no IM bridge).
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest


@pytest.fixture
async def env(env_alice_bob_agent):
    yield env_alice_bob_agent


_HTTP_BASIC_FIELDS = [
    {
        "key": "username",
        "label": {"zh": "用户名", "en": "Username"},
        "input_type": "text",
        "required": True,
        "secret": False,
    },
    {
        "key": "password",
        "label": {"zh": "密码", "en": "Password"},
        "input_type": "password",
        "required": True,
        "secret": True,
    },
]


def _template_body(template_id: str, owner: str, **extra: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "template_id": template_id,
        "owner_type": owner,
        "name": {"zh": template_id, "en": template_id},
        "kind": "http_basic",
        "fields": _HTTP_BASIC_FIELDS,
        "target_policy": {
            "base_url": f"https://{template_id}.example.com",
            "allowed_path_prefixes": ["/api/"],
            "allowed_methods": ["GET"],
        },
    }
    body.update(extra)
    return body


async def _create_template(client: Any, auth: dict[str, str], template_id: str, owner: str) -> Any:
    r = await client.post(
        "/api/admin/credential-templates",
        headers=auth,
        json=_template_body(template_id, owner),
    )
    assert r.status_code == 201, r.text
    return r.json()


async def _create_user_credential(
    client: Any, auth: dict[str, str], template_id: str, name: str
) -> Any:
    r = await client.post(
        "/api/credentials",
        headers=auth,
        json={
            "template_id": template_id,
            "display_name": name,
            "field_values": {"username": "u", "password": "p"},
        },
    )
    assert r.status_code == 201, r.text
    return r.json()


# --- templates ----------------------------------------------------------------


async def test_template_id_required_and_unique(env: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    c, srv, *_ = env
    admin = await _admin_auth(c)
    url = "/api/admin/credential-templates"
    body = _template_body("orders-read", "user")
    del body["template_id"]
    for fields in ({}, {"template_id": None}, {"template_id": ""}, {"template_id": " \t "}):
        res = await c.post(url, headers=admin, json={**body, **fields})
        assert res.status_code == 422, res.text

    body["template_id"] = " Orders-read "
    res = await c.post(url, headers=admin, json=body)
    assert res.status_code == 201, res.text
    assert res.json()["template_id"] == "Orders-read"
    for key in ("Orders-read", " Orders-read ", "connector-legacy"):
        res = await c.post(url, headers=admin, json={**body, "template_id": key})
        assert res.status_code == 422
        assert res.json()["error"]["details"]["issue"] == "template_id_exists"

    # Another request has already inserted the ID after this request's availability check.
    repo = srv.services.credential_template_repo
    with monkeypatch.context() as patch:
        patch.setattr(repo, "reserved", lambda key: False)
        res = await c.post(url, headers=admin, json={**body, "owner_type": "company"})
    assert res.status_code == 422
    assert res.json()["error"]["details"]["issue"] == "template_id_exists"
    assert repo.get("Orders-read").owner_type == "user"


async def test_template_round_trip_and_test_policy(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    c, srv, alice, _, _ = env
    admin = await _admin_auth(c)
    url = "/api/admin/credential-templates"
    op = {"method": "GET", "path": "/api/me"}
    tid = "orders-read"
    body = _template_body(tid, "user", test_operation=op, description={"zh": "旧", "en": "old"})
    res = await c.post(url, headers=admin, json=body)
    assert res.status_code == 201, res.text
    assert res.json()["template_id"] == tid
    url += "/" + tid
    result = await c.patch(
        url, headers=admin, json={"name": {"zh": "新"}, "description": {"en": ""}}
    )
    assert result.json()["test_operation"] == op
    row = srv.services.credential_template_repo.get(tid)
    assert json.loads(row.name_json) == {"zh": "新", "en": tid}
    assert json.loads(row.description_json) == {"zh": "旧", "en": ""}
    for invalid in [
        {"test_operation": {**op, "path": "/api2/me"}},
        {"test_operation": {**op, "method": "POST"}},
        {"target_policy": {**body["target_policy"], "allowed_path_prefixes": ["/else"]}},
    ]:
        assert (await c.patch(url, headers=admin, json=invalid)).status_code == 422
    cred = await _create_user_credential(c, alice, tid, "check")
    assert cred["testable"] and not cred["rotation_due"]
    test_url = f"/api/credentials/{cred['credential_id']}/test"

    async def fail(*args: Any, **kwargs: Any) -> None:
        raise httpx.ConnectError("private network detail")

    async def test_transport(*args: Any, **kwargs: Any) -> httpx.AsyncHTTPTransport:
        return httpx.AsyncHTTPTransport()

    with monkeypatch.context() as patch:
        patch.setattr(
            "octop.infra.credentials.broker.validate_brokered_url",
            lambda *a, **kw: "https://example.com/api/me",
        )
        patch.setattr("octop.infra.credentials.broker.pinned_https_transport", test_transport)
        patch.setattr(httpx.AsyncClient, "send", fail)
        # Use the broker directly so the patched transport does not intercept the ASGI client.
        from octop.infra.errors import MossworkError

        with pytest.raises(MossworkError) as exc:
            await srv.credential_broker.execute_test(
                credential=srv.services.credential_repo.get(cred["credential_id"]), username="alice"
            )
        assert exc.value.status == 502 and "private" not in exc.value.localized_message("en")

    cleared = await c.patch(url, headers=admin, json={"test_operation": None})
    assert cleared.status_code == 409
    assert (await c.get("/api/credentials", headers=alice)).json()[0]["testable"]
    assert (await c.delete(test_url.removesuffix("/test"), headers=alice)).status_code == 200
    cleared = await c.patch(url, headers=admin, json={"test_operation": None})
    assert cleared.json()["test_operation"] is None
    other = await _create_user_credential(c, alice, tid, "no-test")
    assert not other["testable"]
    for locale in ("zh", "en"):
        result = await c.post(
            f"/api/credentials/{other['credential_id']}/test",
            headers={**alice, "Accept-Language": locale},
            json={},
        )
        assert result.status_code == 422
        assert "{reason}" not in result.json()["error"]["message"]


async def test_rotation_delivery_and_manual_cycle(
    env: Any, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from octop.infra.credentials.rotation_reminder import due_basis
    from octop.infra.db.migrate import run_migrations
    from octop.infra.db.pool import SqlitePool
    from octop.infra.db.repos._base import now_ts
    from octop.infra.db.services import build_shared_services

    c, srv, alice, _, _ = env
    admin = await _admin_auth(c)
    body = _template_body("rotation", "user", rotation_policy={"remind_after_days": 1})
    await c.post("/api/admin/credential-templates", headers=admin, json=body)
    cred = await _create_user_credential(c, alice, "rotation", "Rotate me")
    cid, uid = cred["credential_id"], cred["owner_user_id"]
    repos = srv.services.repos
    template = repos.credential_template_repo.get("rotation")
    row = repos.credential_repo.get(cid)
    assert due_basis(row, template, row.created_at + 86399) is None
    assert due_basis(row, template, row.created_at + 86400) == row.created_at
    with srv.services.db.transaction() as conn:
        conn.execute(
            "UPDATE credentials SET created_at = ? WHERE id = ?", (now_ts() - 3 * 86400, row.id)
        )
    assert (await c.get("/api/credentials", headers=alice)).json()[0]["rotation_due"]
    gateway = srv.app_runtime.gateway
    hub = gateway.ws_hub
    job = srv.app_runtime.cron_manager._scheduler.get_job("credential_rotation_reminder")
    assert job is not None
    frames = []

    async def capture(frame: dict[str, Any]) -> None:
        frames.append(frame)

    async def disconnected(frame: dict[str, Any]) -> None:
        raise ConnectionError()

    hub.register("bridge", capture, user_id=uid)
    hub.register("other", capture, user_id=uid + 1, dashboard_notifications=True)
    hub.register("closed", disconnected, user_id=uid, dashboard_notifications=True)
    await job.func()
    assert not frames and not repos.rotation_reminder_repo.list_reminders()
    hub.unregister("closed")
    hub.register("owner", capture, user_id=uid, dashboard_notifications=True)
    empty_db = SqlitePool(tmp_path / "replacement.db")
    try:
        run_migrations(empty_db)
        with monkeypatch.context() as patch:
            replacement = build_shared_services(db=empty_db, paths=srv.paths, config=srv.config)
            patch.setattr(srv, "services", replacement)
            await job.func()
            assert not frames
    finally:
        empty_db.close()
    await job.func()
    await job.func()
    assert frames == [
        {"type": "credential_rotation_reminder", "credential_id": cid, "display_name": "Rotate me"}
    ]
    rotated = await c.post(
        f"/api/credentials/{cid}/rotate",
        headers=alice,
        json={"field_values": {"username": "x", "password": "y"}},
    )
    assert not rotated.json()["rotation_due"]
    with srv.services.db.transaction() as conn:
        conn.execute(
            "UPDATE credentials SET manual_rotated_at = ? WHERE id = ?",
            (now_ts() - 2 * 86400, row.id),
        )
    repos.credential_repo.set_current_version(row.id, 3)
    await job.func()
    await job.func()
    assert len(frames) == 2
    await c.delete(f"/api/credentials/{cid}", headers=alice)
    assert not repos.rotation_reminder_repo.list_reminders()


async def test_template_listing_scoped_by_permission(env: Any) -> None:
    c, _srv, alice_auth, _bob_auth, _aid = env
    admin = await _admin_auth(c)
    await _create_template(c, admin, "t-user-1", "user")
    await _create_template(c, admin, "t-dept-1", "department")
    await _create_template(c, admin, "t-co-1", "company")

    # Regular users only see templates they may instantiate.
    r = await c.get("/api/credential-templates", headers=alice_auth)
    assert r.status_code == 200
    ids = {t["template_id"] for t in r.json()}
    assert ids == {"t-user-1", "shareone-api", "zentao-api"}

    # Admins see everything.
    r = await c.get("/api/credential-templates", headers=admin)
    assert {t["template_id"] for t in r.json()} == {
        "t-user-1",
        "t-dept-1",
        "t-co-1",
        "shareone-api",
        "zentao-api",
    }

    # Regular users cannot reach admin template APIs.
    r = await c.post(
        "/api/admin/credential-templates",
        headers=alice_auth,
        json=_template_body("nope", "user"),
    )
    assert r.status_code == 403


async def test_template_requires_auth_fields(env: Any) -> None:
    c, _srv, _a, _b, _aid = env
    admin = await _admin_auth(c)
    body = _template_body("t-bad", "user")
    body["fields"] = [body["fields"][0]]  # drop password
    r = await c.post("/api/admin/credential-templates", headers=admin, json=body)
    assert r.status_code == 422


async def test_template_422_message_is_localized(env: Any) -> None:
    # P3: the structured issue code replaces the raw English reason.
    c, _srv, _a, _b, _aid = env
    admin = await _admin_auth(c)
    body = _template_body("t-https", "user")
    body["target_policy"]["base_url"] = "http://insecure.example.com"
    r = await c.post("/api/admin/credential-templates", headers=admin, json=body)
    assert r.status_code == 422
    err = r.json()["error"]
    assert err["code"] == "CREDENTIAL_TEMPLATE_INVALID"
    assert err["details"]["issue"] == "base_url_https"
    # Localized sub-reason (zh or en), never the raw English reason string.
    assert "https" in err["message"]
    assert "must be an https:// origin" not in err["message"]


async def test_template_rename_preserves_version_and_disables(env: Any) -> None:
    c, _srv, _a, _b, _aid = env
    admin = await _admin_auth(c)
    created = await _create_template(c, admin, "t-patch", "user")
    r = await c.patch(
        "/api/admin/credential-templates/t-patch",
        headers=admin,
        json={"name": {"zh": "改名", "en": "Renamed"}},
    )
    assert r.status_code == 200
    assert r.json()["version"] == created["version"]
    r = await c.post("/api/admin/credential-templates/t-patch/disable", headers=admin)
    assert r.status_code == 200 and r.json()["status"] == "disabled"


async def test_template_lifecycle(env: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    c, srv, alice, bob, _ = env
    admin = await _admin_auth(c)
    key = "lifecycle"
    path = f"/api/admin/credential-templates/{key}"

    def unexpected_scan(*args: Any, **kwargs: Any) -> None:
        pytest.fail("Template operations must not enumerate skills, agents or workspaces")

    monkeypatch.setattr(srv.services.skill_package_repo, "list_all", unexpected_scan)
    monkeypatch.setattr(srv.services.agent_repo, "list_all", unexpected_scan)
    monkeypatch.setattr(srv.app_runtime.agent_registry, "workspace_for_agent", unexpected_scan)
    tpl = await _create_template(c, admin, key, "user")
    assert (await c.delete(path, headers=admin)).status_code == 409
    cred = await _create_user_credential(c, alice, key, "demo")
    second = await _create_user_credential(c, bob, key, "second")
    assert (await c.get(path, headers=admin)).json()["dependencies"] == {"user": 2}
    assert (
        await c.delete("/api/credentials/" + second["credential_id"], headers=bob)
    ).status_code == 200
    blocked = await c.post(path + "/disable", headers=admin)
    assert blocked.status_code == 409
    assert blocked.json()["error"]["details"]["dependencies"] == {"user": 1}
    assert (await c.patch(path, headers=admin, json={"fields": []})).status_code == 409
    assert (await c.patch(path, headers=admin, json={"name": {"en": "new"}})).status_code == 200
    assert (
        await c.delete("/api/credentials/" + cred["credential_id"], headers=alice)
    ).status_code == 200
    assert (await c.post(path + "/disable", headers=admin)).status_code == 200
    duplicate = await c.post(
        "/api/admin/credential-templates", headers=admin, json=_template_body(key, "user")
    )
    assert duplicate.status_code == 422
    assert duplicate.json()["error"]["details"]["issue"] == "template_id_exists"
    assert (await c.patch(path, headers=admin, json={"fields": []})).json()["status"] == "disabled"
    assert (await c.patch(path, headers=admin, json={"status": "active"})).status_code == 422
    assert (await c.patch(path, headers=admin, json={"fields": tpl["fields"]})).json()[
        "status"
    ] == "disabled"
    assert (await c.patch(path, headers=admin, json={"status": "active"})).json()[
        "status"
    ] == "active"
    assert (await c.post(path + "/disable", headers=admin)).status_code == 200
    assert (await c.delete(path, headers=alice)).status_code == 403
    assert (await c.delete(path, headers=admin)).status_code == 200
    assert (await c.get(path, headers=admin)).status_code == 404
    assert (await c.patch(path, headers=admin, json={"status": "active"})).status_code == 404
    assert (
        await c.post(
            "/api/admin/credential-templates", headers=admin, json=_template_body(key, "user")
        )
    ).status_code == 422


async def test_disable_during_department_lookup(env: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    from octop.infra.credentials.service import CredentialService

    c, srv, _, _, _ = env
    admin = await _admin_auth(c)
    key = "race-department"
    await _create_template(c, admin, key, "department")
    entered, release = asyncio.Event(), asyncio.Event()

    async def departments(self: Any, user_id: int) -> set[str]:
        entered.set()
        await release.wait()
        return {"dept-a"}

    monkeypatch.setattr(CredentialService, "organization_department_ids", departments)
    pending = asyncio.create_task(
        c.post(
            "/api/admin/credentials",
            headers=admin,
            json={
                "template_id": key,
                "display_name": "race",
                "department_ids": ["dept-a"],
                "field_values": {"username": "u", "password": "p"},
            },
        )
    )
    try:
        await asyncio.wait_for(entered.wait(), 10)
        response = await c.post(f"/api/admin/credential-templates/{key}/disable", headers=admin)
        assert response.status_code == 200
    finally:
        release.set()
        created = await pending
    assert created.status_code == 409
    assert srv.services.credential_repo.list_by_template(key) == []


async def test_installed_skill_does_not_block_template_changes(env: Any, tmp_path: Any) -> None:
    import shutil
    from pathlib import Path

    from octop.infra.market import packaged_skills
    from octop.infra.market.skill_installation import LocalSkillMarket

    c, srv, _, _, _ = env
    archive = Path(packaged_skills.__file__).with_name("bundled_skills") / "shareone-1.9.3.zip"
    archives = tmp_path / "archives"
    archives.mkdir()
    shutil.copyfile(archive, archives / archive.name)
    packaged_skills.seed_packaged_skills(srv.services, archives)
    release = srv.services.resource_market_repo.versions("mosswork-skill-shareone")[0]
    owner = srv.user_manager.get_by_id(srv.services.user_repo.get_by_username("alice").id)
    LocalSkillMarket(srv.services).install(owner, release["version_id"], "ShareOne")
    admin = await _admin_auth(c)
    path = "/api/admin/credential-templates/shareone-api"
    detail = await c.get(path, headers=admin)
    assert detail.status_code == 200
    assert detail.json()["dependencies"] == {}
    patch = {"rotation_policy": {"remind_after_days": 30}}
    assert (await c.patch(path, headers=admin, json=patch)).json()["version"] == 2
    assert (await c.post(path + "/disable", headers=admin)).status_code == 200
    assert (await c.delete(path, headers=admin)).status_code == 200


async def test_pending_request_blocks_template_change_until_cancelled(env: Any) -> None:
    from octop.infra.db.repos.credential_requests import CredentialRequestRepo

    c, srv, _, _, aid = env
    admin = await _admin_auth(c)
    key = "pending-request"
    path = f"/api/admin/credential-templates/{key}"
    tpl = await _create_template(c, admin, key, "user")
    user_id = srv.services.user_repo.get_by_username("alice").id
    requests = CredentialRequestRepo(srv.services.db)
    identity = (user_id, aid, "thread", "turn", "call", "demo", "account")
    pending = requests.open(identity, key, tpl["version"], "digest")
    assert (await c.get(path, headers=admin)).json()["dependencies"] == {"requests": 1}
    blocked = await c.post(path + "/disable", headers=admin)
    assert blocked.status_code == 409
    assert blocked.json()["error"]["details"]["dependencies"] == {"requests": 1}
    requests.cancel(pending["request_id"], user_id)
    assert (await c.post(path + "/disable", headers=admin)).status_code == 200


async def test_skill_write_and_lifecycle_conflict(env: Any) -> None:
    from octop.infra.credentials.declaration_guard import async_guard
    from octop.infra.errors import MossworkError
    from octop.infra.skills.skill_package_store import SkillPackageStore

    c, srv, _, _, _ = env
    admin = await _admin_auth(c)
    key = "race-skill"
    path = f"/api/admin/credential-templates/{key}"
    await _create_template(c, admin, key, "user")
    store = SkillPackageStore(
        repo=srv.services.skill_package_repo, root=srv.paths.skill_packages_dir
    )
    package = store.create(name="race", description="", created_by="alice")
    original = b"---\nname: demo\n---\nOriginal"
    store.write_skill(package.id, "demo", [("SKILL.md", original)])
    files = [
        ("SKILL.md", original),
        ("mosswork-services.json", b'[{"id":"DEMO_API_URL","template_ref":"race-skill"}]'),
    ]

    async with async_guard(store.root, store.repo, [files]):
        assert (await c.post(path + "/disable", headers=admin)).status_code == 409

    def rejected_write() -> None:
        with pytest.raises(MossworkError) as err:
            store.write_skill(package.id, "demo", files)
        assert err.value.status == 409
        assert "service_metadata" not in store.skill_document(package.id, "demo")

    async with srv.credential_service.guard_template(key):
        rejected_write()
    assert (await c.post(path + "/disable", headers=admin)).status_code == 200
    rejected_write()
    assert (await c.delete(path, headers=admin)).status_code == 200
    rejected_write()


async def test_disabled_history_detail_and_rotation(env: Any) -> None:
    c, srv, alice, bob, _ = env
    admin = await _admin_auth(c)
    key = "disabled-history"
    path = "/api/admin/credential-templates/" + key
    await _create_template(c, admin, key, "user")
    cred = await _create_user_credential(c, alice, key, "my-credential")
    cid = cred["credential_id"]
    url = "/api/credentials/" + cid
    srv.services.credential_template_repo.set_status(key, "disabled")
    item = (await c.get(url, headers=alice)).json()
    assert item["template_status"] == "disabled"
    assert all(f["configured"] and set(f) == {"key", "label", "configured"} for f in item["fields"])
    assert (await c.get(url, headers=bob)).status_code == 404
    assert (await c.get("/api/admin/credentials/" + cid, headers=admin)).status_code == 404
    assert all(
        row["credential_id"] != cid
        for row in (await c.get("/api/admin/credentials", headers=admin)).json()
    )
    assert (
        await c.post(
            url + "/rotate",
            headers=alice,
            json={"field_values": {"username": "other", "password": "different"}},
        )
    ).status_code == 409
    assert (await c.post(url + "/test", headers=alice, json={})).status_code >= 400
    assert (await c.delete(path, headers=admin)).status_code == 409
    assert (await c.delete(url, headers=alice)).status_code == 200
    assert (await c.delete(path, headers=admin)).status_code == 200


async def test_template_test_path_can_be_set_preserved_and_cleared(env: Any) -> None:
    c, _srv, _a, _b, _aid = env
    admin = await _admin_auth(c)
    await _create_template(c, admin, "test-path", "user")
    path = "/api/admin/credential-templates/test-path"
    operation = {"method": "GET", "path": "/api/me"}
    for changes, expected in (
        ({"test_operation": operation}, operation),
        ({"name": {"en": "Renamed"}}, operation),
        ({"test_operation": None}, None),
    ):
        r = await c.patch(path, headers=admin, json=changes)
        assert r.status_code == 200
        assert r.json()["test_operation"] == expected


# --- credentials --------------------------------------------------------------


async def test_user_credential_create_and_isolation(env: Any) -> None:
    c, _srv, alice_auth, bob_auth, _aid = env
    admin = await _admin_auth(c)
    await _create_template(c, admin, "t-user-1", "user")

    mine = await _create_user_credential(c, alice_auth, "t-user-1", "我的订单账号")

    # Response must carry metadata only — never secret material.
    assert mine["scope_type"] == "user"
    assert "password" not in mine and "username" not in mine
    for forbidden in ("vault_ref", "fingerprint", "secret_blob", "field_values"):
        assert forbidden not in mine

    # Bob sees none of Alice's credentials.
    r = await c.get("/api/credentials", headers=bob_auth)
    assert r.status_code == 200
    assert [x["credential_id"] for x in r.json() if x["scope_type"] == "user"] == []

    # Alice sees her own; detail matches.
    r = await c.get("/api/credentials", headers=alice_auth)
    assert [x["credential_id"] for x in r.json()] == [mine["credential_id"]]
    r = await c.get(f"/api/credentials/{mine['credential_id']}", headers=alice_auth)
    assert r.status_code == 200 and r.json()["display_name"] == "我的订单账号"
    r = await c.get(f"/api/credentials/{mine['credential_id']}", headers=bob_auth)
    assert r.status_code == 404


async def test_admin_creates_own_user_credential_never_for_others(env: Any) -> None:
    c, _srv, alice_auth, _bob_auth, _aid = env
    admin = await _admin_auth(c)
    await _create_template(c, admin, "t-user-2", "user")
    # POST /api/credentials always creates for the *caller*: an admin gets
    # their own user credential (admin vault's user section), and the API
    # offers no path to create one owned by another user.
    r = await c.post(
        "/api/credentials",
        headers=admin,
        json={
            "template_id": "t-user-2",
            "display_name": "admin-own",
            "field_values": {"username": "u", "password": "p"},
        },
    )
    assert r.status_code == 201, r.text
    admin_cred = r.json()
    assert admin_cred["scope_type"] == "user"

    # Alice's vault does not contain the admin's personal credential.
    r = await c.get("/api/credentials", headers=alice_auth)
    assert admin_cred["credential_id"] not in [x["credential_id"] for x in r.json()]

    # User-scope templates stay closed to the org-creation endpoint.
    r = await c.post(
        "/api/admin/credentials",
        headers=admin,
        json={
            "template_id": "t-user-2",
            "display_name": "should-fail",
            "field_values": {"username": "u", "password": "p"},
        },
    )
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "CREDENTIAL_SCOPE_DENIED"


async def test_company_credential_shared_across_users(env: Any) -> None:
    c, _srv, alice_auth, bob_auth, _aid = env
    admin = await _admin_auth(c)
    await _create_template(c, admin, "t-co-1", "company")
    r = await c.post(
        "/api/admin/credentials",
        headers=admin,
        json={
            "template_id": "t-co-1",
            "display_name": "公司共享",
            "field_values": {"username": "cu", "password": "cp"},
        },
    )
    assert r.status_code == 201, r.text
    shared_id = r.json()["credential_id"]

    for auth in (alice_auth, bob_auth):
        r = await c.get("/api/credentials", headers=auth)
        assert shared_id in [x["credential_id"] for x in r.json()]

    # Regular users cannot manage the company credential.
    r = await c.post(f"/api/credentials/{shared_id}/revoke", headers=alice_auth)
    assert r.status_code == 403


async def test_org_credential_admin_rotate_test_authorize_paths(env: Any) -> None:
    """P10: rotate/test/authorize on org credentials via admin endpoints.

    Admin needs no department membership here — the user-side endpoints'
    list_visible gate does not apply to the admin path.
    """
    c, _srv, alice_auth, _bob_auth, _aid = env
    admin = await _admin_auth(c)
    await _create_template(c, admin, "t-co-adm", "company")
    r = await c.post(
        "/api/admin/credentials",
        headers=admin,
        json={
            "template_id": "t-co-adm",
            "display_name": "admin 路径",
            "field_values": {"username": "cu", "password": "cp"},
        },
    )
    assert r.status_code == 201, r.text
    org_id = r.json()["credential_id"]

    # Rotate via admin endpoint succeeds without department membership.
    r = await c.post(
        f"/api/admin/credentials/{org_id}/rotate",
        headers=admin,
        json={"field_values": {"username": "cu2", "password": "cp2"}},
    )
    assert r.status_code == 200, r.text
    assert r.json()["current_version"] == 2

    # Regular users (no credential_templates permission) get 403.
    r = await c.post(
        f"/api/admin/credentials/{org_id}/rotate",
        headers=alice_auth,
        json={"field_values": {"username": "x", "password": "y"}},
    )
    assert r.status_code == 403

    # Test endpoint reaches the broker path (template defines no test_operation
    # → structured 422; what matters is the credential resolves, not 403/404).
    r = await c.post(f"/api/admin/credentials/{org_id}/test", headers=admin, json={})
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "CREDENTIAL_TEMPLATE_INVALID"
    assert r.json()["error"]["details"]["issue"] == "test_operation_missing"
    assert "{reason}" not in r.json()["error"]["message"]

    # User-scope credentials are outside the admin path.
    await _create_template(c, admin, "t-u-adm", "user")
    user_cred = await _create_user_credential(c, alice_auth, "t-u-adm", "alice own")
    for sub in ("rotate", "test", "oauth2/authorize"):
        r = await c.post(
            f"/api/admin/credentials/{user_cred['credential_id']}/{sub}",
            headers=admin,
            json={} if sub != "oauth2/authorize" else None,
        )
        assert r.status_code == 404, sub


async def test_department_credential_fails_closed_without_bridge(env: Any) -> None:
    c, _srv, _a, _b, _aid = env
    admin = await _admin_auth(c)
    await _create_template(c, admin, "t-dept-1", "department")
    r = await c.post(
        "/api/admin/credentials",
        headers=admin,
        json={
            "template_id": "t-dept-1",
            "display_name": "部门共享",
            "field_values": {"username": "du", "password": "dp"},
            "department_ids": ["dept-1"],
        },
    )
    # SQLite test env has no IM bridge → the department dimension fails closed.
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "CREDENTIAL_DEPARTMENT_UNAVAILABLE"


async def test_rotate_revoke_delete_lifecycle(env: Any) -> None:
    c, _srv, alice_auth, _bob_auth, _aid = env
    admin = await _admin_auth(c)
    await _create_template(c, admin, "t-user-3", "user")
    cred = await _create_user_credential(c, alice_auth, "t-user-3", "lifecycle")

    r = await c.post(
        f"/api/credentials/{cred['credential_id']}/rotate",
        headers=alice_auth,
        json={
            "template_id": "t-user-3",
            "display_name": "lifecycle",
            "field_values": {"username": "u2", "password": "p2"},
        },
    )
    assert r.status_code == 200 and r.json()["current_version"] == 2

    r = await c.post(f"/api/credentials/{cred['credential_id']}/revoke", headers=alice_auth)
    assert r.status_code == 200 and r.json()["status"] == "revoked"

    r = await c.delete(f"/api/credentials/{cred['credential_id']}", headers=alice_auth)
    assert r.status_code == 200
    r = await c.get(f"/api/credentials/{cred['credential_id']}", headers=alice_auth)
    assert r.status_code == 404


# --- bindings -----------------------------------------------------------------


async def test_rotation_only_invalidates_grant_on_site_change(env: Any) -> None:
    client, srv, auth, _, agent = env
    initial = {"base_url": "https://example.com/site/", "api_key": "fixture-first"}
    created = await client.post(
        "/api/credentials",
        headers=auth,
        json={"template_id": "shareone-api", "display_name": "Site", "field_values": initial},
    )
    created.raise_for_status()
    cid = created.json()["credential_id"]
    bound = await client.post(
        "/api/credential-bindings",
        headers=auth,
        json={
            "credential_id": cid,
            "consumer_type": "cron_job",
            "consumer_id": "site-job",
            "agent_id": agent,
            "binding_alias": "site",
        },
    )
    bound.raise_for_status()
    binding_id = bound.json()["binding_id"]
    for address, expected in (
        ("https://EXAMPLE.COM:443/site", "active"),
        ("https://example.com/other", "needs_review"),
    ):
        rotated = await client.post(
            f"/api/credentials/{cid}/rotate",
            headers=auth,
            json={"field_values": {"base_url": address, "api_key": "fixture-next"}},
        )
        rotated.raise_for_status()
        assert srv.services.credential_binding_repo.get(binding_id).status == expected


async def test_binding_options_and_cron_binding_rules(env: Any) -> None:
    c, _srv, alice_auth, bob_auth, aid = env
    admin = await _admin_auth(c)
    await _create_template(c, admin, "t-user-4", "user")
    await _create_template(c, admin, "t-co-2", "company")
    mine = await _create_user_credential(c, alice_auth, "t-user-4", "mine")

    r = await c.post(
        "/api/admin/credentials",
        headers=admin,
        json={
            "template_id": "t-co-2",
            "display_name": "company-2",
            "field_values": {"username": "cu", "password": "cp"},
        },
    )
    company_id = r.json()["credential_id"]

    r = await c.get(
        "/api/credential-bindings/options", headers=alice_auth, params={"template_id": "t-co-2"}
    )
    assert r.status_code == 200
    groups = r.json()["options"]
    assert [x["credential_id"] for x in groups["company"]] == [company_id]
    assert groups["mine"] == [] and groups["department"] == []

    for viewer, expected_ids in ((alice_auth, [mine["credential_id"]]), (bob_auth, [])):
        r = await c.get(
            "/api/credential-bindings/options", headers=viewer, params={"template_id": "t-user-4"}
        )
        assert r.status_code == 200
        groups = r.json()["options"]
        assert [row["credential_id"] for row in groups["mine"]] == expected_ids
        assert groups["department"] == [] and groups["company"] == []

    # A cron binding on Alice's own agent works and is listed back.
    r = await c.post(
        "/api/credential-bindings",
        headers=alice_auth,
        json={
            "credential_id": mine["credential_id"],
            "consumer_type": "cron_job",
            "consumer_id": "cron-1",
            "agent_id": aid,
            "binding_alias": "orders",
        },
    )
    assert r.status_code == 201, r.text
    binding = r.json()
    assert binding["binding_alias"] == "orders" and binding["status"] == "active"

    # Same alias on the same agent is rejected (ambiguity guard).
    r = await c.post(
        "/api/credential-bindings",
        headers=alice_auth,
        json={
            "credential_id": company_id,
            "consumer_type": "cron_job",
            "consumer_id": "cron-2",
            "agent_id": aid,
            "binding_alias": "orders",
        },
    )
    assert r.status_code == 403

    # Bob cannot bind Alice's credential.
    r = await c.post(
        "/api/credential-bindings",
        headers=bob_auth,
        json={
            "credential_id": mine["credential_id"],
            "consumer_type": "cron_job",
            "consumer_id": "cron-9",
            "agent_id": aid,
            "binding_alias": "steal",
        },
    )
    assert r.status_code == 404

    # Alice deletes her binding.
    r = await c.delete(f"/api/credential-bindings/{binding['binding_id']}", headers=alice_auth)
    assert r.status_code == 200
    r = await c.get("/api/credential-bindings", headers=alice_auth, params={"agent_id": aid})
    assert all(b["binding_id"] != binding["binding_id"] for b in r.json())


async def test_admin_credential_audit_lists_events(env: Any) -> None:
    c, _srv, alice_auth, _bob_auth, _aid = env
    admin = await _admin_auth(c)
    await _create_template(c, admin, "t-user-5", "user")
    await _create_user_credential(c, alice_auth, "t-user-5", "audited")

    r = await c.get("/api/admin/credential-audit", headers=admin)
    assert r.status_code == 200
    actions = {row["action"] for row in r.json()}
    assert "credential.template.create" in actions
    assert "credential.create" in actions

    # Regular users cannot read the audit.
    r = await c.get("/api/admin/credential-audit", headers=alice_auth)
    assert r.status_code == 403


async def test_two_skills_can_replace_the_same_alias_independently(env: Any) -> None:
    c, srv, alice, _, agent = env
    await _create_template(c, await _admin_auth(c), "shared", "user")
    first = await _create_user_credential(c, alice, "shared", "first")
    second = await _create_user_credential(c, alice, "shared", "second")
    ws = srv.app_runtime.agent_registry.workspace_for_agent(agent)
    url = "/api/credential-bindings"
    body = {
        "consumer_type": "agent_skill",
        "agent_id": agent,
        "requirement_id": "account",
        "binding_alias": "account",
        "credential_id": first["credential_id"],
    }
    saved = {}
    for slug in ("orders", "stock"):
        await ws.awrite_text(
            f"skills/{slug}/SKILL.md",
            f"---\nname: {slug}\nmosswork:\n  credential_requirements:\n    - id: account\n      template_ref: shared\n---\nQuery",
        )
        res = await c.post(url, headers=alice, json={**body, "consumer_id": slug})
        assert res.status_code == 201, res.text
        saved[slug] = res.json()["binding_id"]
    assert saved["orders"] != saved["stock"]
    res = await c.post(
        url,
        headers=alice,
        json={**body, "consumer_id": "orders", "credential_id": second["credential_id"]},
    )
    assert res.status_code == 201
    assert res.json()["binding_id"] == saved["orders"]
    invalid = await c.post(
        url, headers=alice, json={**body, "consumer_id": "orders", "requirement_id": "missing"}
    )
    assert invalid.status_code == 403
    assert (await c.delete(f"{url}/{saved['stock']}", headers=alice)).is_success
    remaining = (await c.get(url, headers=alice, params={"agent_id": agent})).json()
    assert [item["binding_id"] for item in remaining if item["status"] == "active"] == [
        saved["orders"]
    ]


async def test_cron_references_bindings_with_validation(env: Any) -> None:
    c, _srv, alice_auth, bob_auth, aid = env
    admin = await _admin_auth(c)
    await _create_template(c, admin, "t-cron", "user")
    cred = await _create_user_credential(c, alice_auth, "t-cron", "cron-cred")

    r = await c.post(
        "/api/credential-bindings",
        headers=alice_auth,
        json={
            "credential_id": cred["credential_id"],
            "consumer_type": "cron_job",
            "consumer_id": "cron-future",
            "agent_id": aid,
            "binding_alias": "cron-alias",
        },
    )
    assert r.status_code == 201, r.text
    binding_id = r.json()["binding_id"]

    url = f"/api/agents/{aid}/cron"
    initial = (await c.get(url, headers=alice_auth)).json()
    rejected = await c.post(
        url,
        headers=alice_auth,
        json={
            "trigger": "interval:3600",
            "prompt": "wrong task",
            "credential_binding_ids": [binding_id],
        },
    )
    assert rejected.status_code == 403
    assert (await c.get(url, headers=alice_auth)).json() == initial
    assert (await c.delete(f"/api/credential-bindings/{binding_id}", headers=alice_auth)).is_success
    workspace = _srv.app_runtime.agent_registry.workspace_for_agent(aid)
    await workspace.awrite_text(
        "skills/orders/SKILL.md",
        "---\nname: orders\ndescription: test\nmosswork:\n  credential_requirements:\n    - id: account\n      template_ref: t-cron\n---\nQuery",
    )
    bound = await c.post(
        "/api/credential-bindings",
        headers=alice_auth,
        json={
            "credential_id": cred["credential_id"],
            "consumer_type": "agent_skill",
            "consumer_id": "orders",
            "requirement_id": "account",
            "agent_id": aid,
            "binding_alias": "cron-alias",
        },
    )
    assert bound.status_code == 201, bound.text
    binding_id = bound.json()["binding_id"]
    r = await c.post(
        f"/api/agents/{aid}/cron",
        headers=alice_auth,
        json={
            "trigger": "interval:3600",
            "prompt": "use credential_http with cron-alias",
            "credential_binding_ids": [binding_id],
        },
    )
    assert r.status_code == 201, r.text
    cron = r.json()
    assert cron["credential_binding_ids"] == [binding_id]

    path = "/api/admin/credential-templates/t-cron"
    counts = {"user": 1, "bindings": 1, "tasks": 1}
    assert (await c.get(path, headers=admin)).json()["dependencies"] == counts
    blocked = await c.post(path + "/disable", headers=admin)
    assert blocked.status_code == 409
    assert blocked.json()["error"]["details"]["dependencies"] == counts

    # Unknown binding ids are rejected before the cron is created.
    r = await c.post(
        f"/api/agents/{aid}/cron",
        headers=alice_auth,
        json={
            "trigger": "interval:3600",
            "prompt": "broken reference",
            "credential_binding_ids": ["bind_missing"],
        },
    )
    assert r.status_code == 403

    # Bob cannot reference Alice's binding even on a shared agent.
    r = await c.post(
        f"/api/agents/{aid}/cron",
        headers=bob_auth,
        json={
            "trigger": "interval:3600",
            "prompt": "steal reference",
            "credential_binding_ids": [binding_id],
        },
    )
    assert r.status_code == 403

    rejected = await c.patch(
        f"{url}/{cron['id']}",
        headers=alice_auth,
        json={
            "prompt": "must not persist",
            "credential_binding_ids": ["bind_missing"],
        },
    )
    assert rejected.status_code == 403
    unchanged = (await c.get(f"{url}/{cron['id']}", headers=alice_auth)).json()
    assert unchanged["prompt"] == cron["prompt"]
    assert unchanged["credential_binding_ids"] == [binding_id]
    r = await c.patch(
        f"/api/agents/{aid}/cron/{cron['id']}",
        headers=alice_auth,
        json={"credential_binding_ids": []},
    )
    assert r.status_code == 200
    assert r.json()["credential_binding_ids"] == []
    r = await c.get(f"/api/agents/{aid}/cron/{cron['id']}", headers=alice_auth)
    assert r.json()["credential_binding_ids"] == []


async def test_connector_credential_migration(env: Any) -> None:
    c, srv, alice_auth, bob_auth, _aid = env
    admin = await _admin_auth(c)
    # Seed a legacy connector instance with an encrypted blob (pre-vault path).
    from octop.infra.connectors.crypto import encrypt_credentials
    from octop.infra.db.repos.connectors import ConnectorRepo

    repo = ConnectorRepo(srv.services.db)
    repo.create(
        instance_id="inst-e2e-legacy",
        user_id=1,
        kind="custom-mcp",
        display_name="legacy",
        mcp_server_name="legacy-server",
    )
    blob = encrypt_credentials(srv.services.secret_repo, {"token": "legacy-secret"})
    repo.upsert_credentials(instance_id="inst-e2e-legacy", blob=blob)

    # Bob cannot migrate someone else's connector.
    r = await c.post("/api/connectors/inst-e2e-legacy/migrate-credential", headers=bob_auth)
    assert r.status_code == 403

    # The owner migrates; the response verifies the vault read-back.
    r = await c.post("/api/connectors/inst-e2e-legacy/migrate-credential", headers=admin)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["verified"] is True and body["credential_ref"]

    path = "/api/admin/credential-templates/connector-legacy"
    assert (await c.get(path, headers=admin)).json()["dependencies"]["system"] == 1
    assert (await c.post(path + "/disable", headers=admin)).status_code == 409

    # Idempotent: a second call is rejected.
    r = await c.post("/api/connectors/inst-e2e-legacy/migrate-credential", headers=admin)
    assert r.status_code == 409

    # The legacy blob survives as the rollback source; ref is recorded.
    row = repo.get("inst-e2e-legacy")
    assert row is not None
    assert row.credential_blob is not None
    assert row.credential_ref == body["credential_ref"]

    # Audit trail contains the migration event without the secret.
    r = await c.get("/api/admin/credential-audit", headers=admin)
    actions = {row["action"] for row in r.json()}
    assert "credential.connector.migrate_legacy" in actions

    # Rollback: clearing the ref restores the legacy pathway.
    repo.set_credential_ref("inst-e2e-legacy", None)
    row = repo.get("inst-e2e-legacy")
    assert row is not None and row.credential_ref is None


async def test_department_visibility_with_bridge_membership(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Department credentials become visible per the live org membership.

    The SQLite env has no IM bridge, so both bridge-touching service methods
    are monkeypatched (plan §12.4): department resolution returns a per-user
    controlled department and the org directory returns a fixed id set.
    """
    from octop.infra.credentials.service import CredentialService

    c, srv, alice_auth, bob_auth, _aid = env
    alice_id = srv.services.user_repo.get_by_username("alice").id
    bob_id = srv.services.user_repo.get_by_username("bob").id
    dept_by_user = {alice_id: "dept-a", bob_id: "dept-b"}

    async def fake_department_id(self, user_id):
        return dept_by_user.get(user_id)

    async def fake_org_departments(self, actor_id):
        return {"dept-a", "dept-b", "dept-c"}

    monkeypatch.setattr(CredentialService, "department_id_of", fake_department_id)
    monkeypatch.setattr(CredentialService, "organization_department_ids", fake_org_departments)

    admin = await _admin_auth(c)
    await _create_template(c, admin, "t-dept-vis", "department")
    # Two department credentials with disjoint department sets.
    r = await c.post(
        "/api/admin/credentials",
        headers=admin,
        json={
            "template_id": "t-dept-vis",
            "display_name": "dept-a-cred",
            "field_values": {"username": "u", "password": "p"},
            "department_ids": ["dept-a"],
        },
    )
    assert r.status_code == 201, r.text
    cred_a = r.json()["credential_id"]
    r = await c.post(
        "/api/admin/credentials",
        headers=admin,
        json={
            "template_id": "t-dept-vis",
            "display_name": "dept-b-cred",
            "field_values": {"username": "u", "password": "p"},
            "department_ids": ["dept-b"],
        },
    )
    assert r.status_code == 201, r.text
    cred_b = r.json()["credential_id"]

    # Each user sees exactly their department's credential.
    r = await c.get("/api/credentials", headers=alice_auth)
    dept_ids = [x["credential_id"] for x in r.json() if x["scope_type"] == "department"]
    assert dept_ids == [cred_a]
    r = await c.get("/api/credentials", headers=bob_auth)
    dept_ids = [x["credential_id"] for x in r.json() if x["scope_type"] == "department"]
    assert dept_ids == [cred_b]

    # Binding options group them under "department".
    r = await c.get(
        "/api/credential-bindings/options",
        headers=alice_auth,
        params={"template_id": "t-dept-vis"},
    )
    groups = r.json()["options"]
    assert [x["credential_id"] for x in groups["department"]] == [cred_a]
    assert groups["mine"] == [] and groups["company"] == []

    # Unknown departments are still rejected against the directory.
    r = await c.post(
        "/api/admin/credentials",
        headers=admin,
        json={
            "template_id": "t-dept-vis",
            "display_name": "bad",
            "field_values": {"username": "u", "password": "p"},
            "department_ids": ["dept-zz"],
        },
    )
    assert r.status_code == 422


async def test_admin_manages_org_credentials_beyond_personal_visibility(env: Any) -> None:
    """Admins without a department must still revoke/delete org credentials
    (found live on the 157 PG deployment; personal-visibility must not gate
    the admin manage path)."""
    c, _srv, alice_auth, _bob_auth, _aid = env
    admin = await _admin_auth(c)
    await _create_template(c, admin, "t-org-mgmt-dept", "department")
    await _create_template(c, admin, "t-org-mgmt-co", "company")
    from octop.infra.credentials.service import CredentialService

    orig_dept = CredentialService.department_id_of
    orig_org = CredentialService.organization_department_ids

    async def fake_dept(self, user_id):
        return None  # admin has no department at all

    async def fake_org(self, actor_id):
        return {"dept-x"}

    CredentialService.department_id_of = fake_dept
    CredentialService.organization_department_ids = fake_org
    try:
        r = await c.post(
            "/api/admin/credentials",
            headers=admin,
            json={
                "template_id": "t-org-mgmt-dept",
                "display_name": "dept-mgmt",
                "field_values": {"username": "u", "password": "p"},
                "department_ids": ["dept-x"],
            },
        )
        assert r.status_code == 201, r.text
        dept_id = r.json()["credential_id"]
        r = await c.post(
            "/api/admin/credentials",
            headers=admin,
            json={
                "template_id": "t-org-mgmt-co",
                "display_name": "co-mgmt",
                "field_values": {"username": "u", "password": "p"},
            },
        )
        assert r.status_code == 201, r.text
        co_id = r.json()["credential_id"]

        # Revoke via the admin endpoint must not 404 on visibility.
        r = await c.post(f"/api/admin/credentials/{dept_id}/revoke", headers=admin)
        assert r.status_code == 200 and r.json()["status"] == "revoked"
        # Delete both org credentials (force-cascade path included).
        r = await c.delete(f"/api/admin/credentials/{dept_id}?force=true", headers=admin)
        assert r.status_code == 200
        r = await c.delete(f"/api/admin/credentials/{co_id}?force=true", headers=admin)
        assert r.status_code == 200
        r = await c.get("/api/admin/credentials", headers=admin)
        ids = {x["credential_id"] for x in r.json()}
        assert dept_id not in ids and co_id not in ids
    finally:
        CredentialService.department_id_of = orig_dept
        CredentialService.organization_department_ids = orig_org


async def _admin_auth(client: Any) -> dict[str, str]:
    from tests.support.auth import auth_header

    return await auth_header(client)
