"""Administrator knowledge assignment through the same API used by employee clients."""

from octop.api.app import build_app
from octop.infra.knowledge.service import KnowledgeService
from tests.support.auth import create_user


async def test_employee_knowledge_assignment_browsing_revocation_and_acl(env):
    client, server, admin_auth = env
    employee_auth = await create_user(
        client, admin_auth, username="knowledge_employee", permissions=["knowledge_bases"]
    )
    other_auth = await create_user(client, admin_auth, username="knowledge_other")
    manager_auth = await create_user(
        client, admin_auth, username="knowledge_user_manager", permissions=["users"]
    )
    services = server.services
    admin_id = services.user_repo.get_by_username("admin").id
    employee_id = services.user_repo.get_by_username("knowledge_employee").id
    base = services.knowledge_repo.create_base(owner_user_id=admin_id, name="Staff procedures")
    shared = services.knowledge_repo.create_base(
        owner_user_id=admin_id, name="All staff", shared=True
    )
    doc = services.knowledge_repo.create_document(
        kb_id=base.id, filename="procedures.md", content_type="text/markdown", byte_size=0
    )

    access_url = f"/api/users/{employee_id}/knowledge-bases"
    assert (await client.get(access_url, headers=manager_auth)).status_code == 403
    assert (
        await client.patch(
            f"/api/users/{employee_id}",
            headers=manager_auth,
            json={"knowledge_base_ids": [base.id]},
        )
    ).status_code == 403
    denied = await client.post("/api/knowledge-bases", headers=employee_auth, json={"name": "Mine"})
    assert denied.status_code == 403
    for method in (client.get, client.put):
        kwargs = {"json": {"knowledge_base_ids": [base.id]}} if method == client.put else {}
        response = await method(access_url, headers=employee_auth, **kwargs)
        assert response.status_code == 403
    options = await client.get(access_url, headers=admin_auth)
    assert options.status_code == 200, options.text
    assert options.json()["knowledge_base_ids"] == []
    assert {item["id"] for item in options.json()["items"]} == {base.id, shared.id}
    before = (await client.get("/api/client-config/status", headers=employee_auth)).json()[
        "revision"
    ]
    assigned = await client.put(
        access_url, headers=admin_auth, json={"knowledge_base_ids": [base.id]}
    )
    assert assigned.status_code == 200, assigned.text
    assert assigned.json()["knowledge_base_ids"] == [base.id]
    after = (await client.get("/api/client-config/status", headers=employee_auth)).json()[
        "revision"
    ]
    assert before != after
    for auth, expected in ((employee_auth, {base.id, shared.id}), (other_auth, {shared.id})):
        listed = await client.get("/api/knowledge-bases", headers=auth)
        assert listed.status_code == 200
        assert {row["id"] for row in listed.json()} == expected
    documents_url = f"/api/knowledge-bases/{base.id}/documents"
    documents = await client.get(documents_url, headers=employee_auth)
    assert documents.status_code == 200
    assert documents.json()[0]["id"] == doc.id
    assert (await client.get(documents_url, headers=other_auth)).status_code == 403
    assert (
        await client.patch(
            f"/api/knowledge-bases/{base.id}", headers=employee_auth, json={"name": "Changed"}
        )
    ).status_code == 403
    assert (
        await client.delete(f"/api/knowledge-bases/{base.id}", headers=employee_auth)
    ).status_code == 403

    invalid = await client.patch(
        f"/api/users/{employee_id}",
        headers=admin_auth,
        json={"display_name": "Should not change", "knowledge_base_ids": ["missing"]},
    )
    assert invalid.status_code == 404
    assert services.user_repo.get(employee_id).display_name is None
    assert services.knowledge_repo.assigned_base_ids(employee_id) == [base.id]
    revoked = await client.patch(
        f"/api/users/{employee_id}", headers=admin_auth, json={"knowledge_base_ids": []}
    )
    assert revoked.status_code == 200, revoked.text
    assert (await client.get(documents_url, headers=employee_auth)).status_code == 403
    assert (
        KnowledgeService(services).get_readable_base(shared.id, actor_user_id=employee_id).id
        == shared.id
    )

    spec = build_app(server).openapi()
    for method in ("get", "put"):
        operation = spec["paths"]["/api/users/{user_id}/knowledge-bases"][method]
        assert operation["summary"]
        assert operation["responses"]["200"]["content"]["application/json"]["schema"]


async def test_role_and_employee_grants_use_the_target_role(env, monkeypatch):
    from octop.infra.users.model_access import ModelAccess

    client, server, auth = env
    await create_user(client, auth, username="former_admin", role="admin")
    services = server.services
    target = services.user_repo.get_by_username("former_admin")
    admin = services.user_repo.get_by_username("admin")
    base = services.knowledge_repo.create_base(owner_user_id=admin.id, name="Onboarding")
    services.provider_repo.create(
        name="demo",
        kind="openai",
        base_url="https://model.example/v1",
        api_key="test",
        models_json='[{"id":"demo-model","enabled":true}]',
    )
    data = {
        "role": "user",
        "knowledge_base_ids": [base.id],
        "model_access": {"model_refs": ["demo/demo-model"], "expected_revision": "0"},
        "capability_access": {
            "skill_ids": [],
            "expected_revision": server.employee_resources.state(target.id)["revision"],
        },
    }
    url = f"/api/users/{target.id}"
    invalid = await client.patch(
        url,
        headers=auth,
        json={
            **data,
            "capability_access": {
                "skill_ids": [],
                "expected_revision": server.employee_resources.state(target.id)["revision"] + 1,
            },
        },
    )
    assert invalid.status_code == 409, invalid.text
    assert services.user_repo.get(target.id).role == "admin"
    assert services.knowledge_repo.assigned_base_ids(target.id) == []
    assert ModelAccess(services)._stored(target.id)[0]["model_refs"] == []
    from octop.infra.db.repos.employee_resources import EmployeeResourceRepo
    from octop.infra.db.repos.expert_assignments import AssignmentConflict
    from octop.infra.users.employee_resources import PLATFORM_SKILLS

    chosen_skill = sorted(PLATFORM_SKILLS)[0]
    data["capability_access"]["skill_ids"] = [chosen_skill]
    save_skills = EmployeeResourceRepo.save_direct_skills

    def fail_after_save(repo, *args):
        assert save_skills(repo, *args)
        with repo.db.connect() as conn:
            assert (
                conn.execute("SELECT role FROM users WHERE id=?", (target.id,)).fetchone()[0]
                == "user"
            )
        raise AssignmentConflict("policy_revision_conflict")

    with monkeypatch.context() as fault:
        fault.setattr(EmployeeResourceRepo, "save_direct_skills", fail_after_save)
        late = await client.patch(url, headers=auth, json=data)
    assert late.status_code == 409, late.text
    assert services.user_repo.get(target.id) == target
    assert services.knowledge_repo.assigned_base_ids(target.id) == []
    assert ModelAccess(services)._stored(target.id)[0] == {"model_refs": [], "revision": "0"}
    assert services.employee_resource_repo.skills(target.id) == []
    from octop.infra.users.model_access import MODEL_ACCESS_POLICY

    persist = server.employee_resources.set_role_with_grants

    def intervening_edit(**kwargs):
        assert services.user_policy_repo.compare_and_set(
            target.id,
            MODEL_ACCESS_POLICY,
            expected=None,
            value='{"model_refs":[],"revision":"concurrent"}',
            actor="admin",
            action="employee.models",
        )
        return persist(**kwargs)

    with monkeypatch.context() as race:
        race.setattr(server.employee_resources, "set_role_with_grants", intervening_edit)
        stale = await client.patch(url, headers=auth, json=data)
    assert stale.status_code == 409, stale.text
    assert services.user_repo.get(target.id) == target
    assert services.knowledge_repo.assigned_base_ids(target.id) == []
    assert services.employee_resource_repo.skills(target.id) == []
    assert ModelAccess(services)._stored(target.id)[0]["revision"] == "concurrent"
    data["model_access"]["expected_revision"] = "concurrent"
    result = await client.patch(url, headers=auth, json=data)
    assert result.status_code == 200, result.text
    assert services.user_repo.get(target.id).role == "user"
    assert services.knowledge_repo.assigned_base_ids(target.id) == [base.id]
    assert ModelAccess(services).get(target.id)["model_refs"] == ["demo/demo-model"]
