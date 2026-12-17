"""tests/unit/db/test_repo_credentials.py"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from octop.infra.db.migrate import run_migrations
from octop.infra.db.pool import SqlitePool
from octop.infra.db.repos.credentials import (
    CredentialBindingRepo,
    CredentialRepo,
    CredentialTemplateRepo,
    TemplateIdExists,
)
from octop.infra.db.repos.users import UserRepo


@pytest.fixture
def db(tmp_path: Path) -> SqlitePool:
    pool = SqlitePool(tmp_path / "c.db")
    run_migrations(pool)
    return pool


@pytest.fixture
def user_id(db: SqlitePool) -> int:
    repo = UserRepo(db)
    repo.create(username="alice", password_hash="h", role="user")
    repo.create(username="bob", password_hash="h", role="user")
    return repo.get_by_username("alice").id


@pytest.fixture
def bob_id(db: SqlitePool) -> int:
    return UserRepo(db).get_by_username("bob").id


@pytest.fixture
def templates(db: SqlitePool) -> CredentialTemplateRepo:
    return CredentialTemplateRepo(db)


@pytest.fixture
def creds(db: SqlitePool) -> CredentialRepo:
    return CredentialRepo(db)


@pytest.fixture
def bindings(db: SqlitePool) -> CredentialBindingRepo:
    return CredentialBindingRepo(db)


def _mk_template(
    templates: CredentialTemplateRepo, template_id: str, *, owner: str = "user"
) -> None:
    templates.create(
        template_id=template_id,
        owner_type=owner,
        name_json=json.dumps({"zh": "n", "en": "n"}),
        description_json="{}",
        kind="http_basic",
        delivery="brokered_http",
        fields_json="[]",
        target_policy_json=json.dumps(
            {"base_url": "https://x.example.com", "allowed_path_prefixes": ["/api/"]}
        ),
        consumer_types_json='["agent_skill","cron_job"]',
        test_operation_json=None,
        rotation_policy_json=None,
        created_by="alice",
    )


def _mk_credential(creds: CredentialRepo, *, tpl: str, owner: int, scope: str) -> object:
    return creds.create(
        template_id=tpl,
        owner_user_id=owner,
        display_name=f"{scope}-{tpl}",
        scope_type=scope,
        expires_at=None,
        created_by="alice",
    )


class TestTemplates:
    def test_create_get_list_update(self, templates):
        _mk_template(templates, "tpl-a")
        row = templates.get("tpl-a")
        assert row is not None and row.owner_type == "user" and row.version == 1
        _mk_template(templates, "tpl-b", owner="company")
        assert [t.template_id for t in templates.list()] == ["tpl-b", "tpl-a"]
        assert [t.template_id for t in templates.list(status="active")] == [
            "tpl-b",
            "tpl-a",
        ]
        updated = templates.update("tpl-a", version=2, name_json='{"zh":"n2","en":"n2"}')
        assert updated is not None and updated.version == 2
        templates.set_status("tpl-a", "disabled")
        assert templates.get("tpl-a").status == "disabled"

    def test_duplicate_template_id_rejected(self, templates):
        _mk_template(templates, "tpl-a")
        with pytest.raises(TemplateIdExists):
            _mk_template(templates, "tpl-a", owner="company")
        assert [(t.template_id, t.owner_type) for t in templates.list()] == [("tpl-a", "user")]


class TestVisibility:
    def test_three_scopes(self, creds, user_id, bob_id, templates):
        _mk_template(templates, "t-user")
        _mk_template(templates, "t-dept", owner="department")
        _mk_template(templates, "t-co", owner="company")
        mine = _mk_credential(creds, tpl="t-user", owner=user_id, scope="user")
        bobs = _mk_credential(creds, tpl="t-user", owner=bob_id, scope="user")
        company = _mk_credential(creds, tpl="t-co", owner=bob_id, scope="company")
        dept = _mk_credential(creds, tpl="t-dept", owner=bob_id, scope="department")
        creds.set_department_links(dept.id, ["dept-1"])

        seen_ids = {c.id for c in creds.list_visible(user_id, "dept-1")}
        assert seen_ids == {mine.id, company.id, dept.id}
        assert bobs.id not in seen_ids

        # A user in a different department sees no department credential.
        seen_other = {c.id for c in creds.list_visible(user_id, "dept-2")}
        assert seen_other == {mine.id, company.id}

        # No department at all: still own + company, fail closed on department.
        seen_none = {c.id for c in creds.list_visible(user_id, None)}
        assert seen_none == {mine.id, company.id}

    def test_deleted_hidden(self, creds, user_id, templates):
        _mk_template(templates, "t-user")
        row = _mk_credential(creds, tpl="t-user", owner=user_id, scope="user")
        creds.set_status(row.id, "deleted")
        assert creds.list_visible(user_id, None) == []

    def test_overlapping_department_sets(self, creds, templates):
        _mk_template(templates, "t-dept", owner="department")
        a = _mk_credential(creds, tpl="t-dept", owner=1, scope="department")
        b = _mk_credential(creds, tpl="t-dept", owner=1, scope="department")
        creds.set_department_links(a.id, ["dept-1", "dept-2"])
        creds.set_department_links(b.id, ["dept-2", "dept-3"])
        # dept-2 is covered by both credentials (allowed overlap).
        seen = {c.id for c in creds.list_visible(9, "dept-2")}
        assert seen == {a.id, b.id}
        assert creds.list_department_links(a.id) == ["dept-1", "dept-2"]

    def test_admin_listing(self, creds, templates):
        _mk_template(templates, "t-dept", owner="department")
        _mk_template(templates, "t-co", owner="company")
        _mk_credential(creds, tpl="t-dept", owner=1, scope="department")
        _mk_credential(creds, tpl="t-co", owner=1, scope="company")
        assert len(creds.list_admin(scope_type="department")) == 1
        assert len(creds.list_admin(scope_type="company")) == 1
        assert len(creds.list_admin(template_id="t-dept")) == 1


class TestRotationAndLifecycle:
    def test_current_version_monotonic(self, creds, user_id, templates):
        _mk_template(templates, "t-user")
        row = _mk_credential(creds, tpl="t-user", owner=user_id, scope="user")
        creds.set_current_version(row.id, 2)
        creds.set_current_version(row.id, 2)  # idempotent
        creds.set_current_version(row.id, 1)  # must not regress
        fresh = creds.get(row.credential_id)
        assert fresh.current_version == 2 and fresh.rotated_at is not None

    def test_delete_cleans_versions_and_links(self, creds, db, user_id, templates):
        _mk_template(templates, "t-dept", owner="department")
        row = _mk_credential(creds, tpl="t-dept", owner=user_id, scope="department")
        creds.set_department_links(row.id, ["d"])
        with db.transaction() as conn:
            conn.execute(
                "INSERT INTO credential_versions"
                " (credential_version_id, credential_id, version, secret_blob,"
                "  fingerprint, created_by, created_at)"
                " VALUES ('v1', ?, 1, X'00', 'fp', 'a', 0)",
                (row.id,),
            )
        creds.delete(row.id)
        assert creds.get(row.credential_id) is None
        with db.connect() as conn:
            assert (
                conn.execute(
                    "SELECT COUNT(*) c FROM credential_versions WHERE credential_id = ?",
                    (row.id,),
                ).fetchone()["c"]
                == 0
            )


class TestBindings:
    def _bind(self, bindings, credential_db_id, *, alias="orders", agent="AG", user=1):
        return bindings.create_or_replace(
            credential_db_id=credential_db_id,
            consumer_type="agent_skill",
            consumer_id="order-query",
            agent_id=agent,
            binding_alias=alias,
            user_id=user,
            requirement_id="orders-api",
            requirement_digest="d1",
            created_by="alice",
        )

    def test_create_and_replace_same_key(self, bindings, creds, user_id, templates):
        _mk_template(templates, "t-user")
        c1 = _mk_credential(creds, tpl="t-user", owner=user_id, scope="user")
        c2 = _mk_credential(creds, tpl="t-user", owner=user_id, scope="user")
        first = self._bind(bindings, c1.id)
        second = bindings.create_or_replace(
            credential_db_id=c2.id,
            consumer_type="agent_skill",
            consumer_id="order-query",
            agent_id="AG",
            binding_alias="orders",
            user_id=user_id,
            requirement_id="orders-api",
            requirement_digest="d2",
            created_by="alice",
        )
        assert second.binding_id == first.binding_id  # replaced, not duplicated
        assert second.credential_id == c2.id and second.requirement_digest == "d2"
        assert (
            len(
                bindings.list_by_consumer(
                    consumer_type="agent_skill", consumer_id="order-query", agent_id="AG"
                )
            )
            == 1
        )

    def test_same_alias_same_agent_two_consumer_types_coexist(
        self, bindings, creds, user_id, templates
    ):
        _mk_template(templates, "t-user")
        c = _mk_credential(creds, tpl="t-user", owner=user_id, scope="user")
        self._bind(bindings, c.id, alias="shared")
        bindings.create_or_replace(
            credential_db_id=c.id,
            consumer_type="cron_job",
            consumer_id="cron-1",
            agent_id="AG",
            binding_alias="shared",
            user_id=user_id,
            requirement_id=None,
            requirement_digest="pd1",
            created_by="alice",
        )
        # Both resolve by (alias, agent) — the broker treats >1 as ambiguous.
        rows = bindings.find_active_by_alias("shared", "AG")
        assert len(rows) == 2

    def test_connector_instance_replace_with_null_agent(self, bindings, creds, templates):
        _mk_template(templates, "t-user")
        c = _mk_credential(creds, tpl="t-user", owner=1, scope="user")
        b1 = bindings.create_or_replace(
            credential_db_id=c.id,
            consumer_type="connector_instance",
            consumer_id="inst-1",
            agent_id=None,
            binding_alias="inst-1",
            user_id=1,
            requirement_id=None,
            requirement_digest="d",
            created_by="alice",
        )
        b2 = bindings.create_or_replace(
            credential_db_id=c.id,
            consumer_type="connector_instance",
            consumer_id="inst-1",
            agent_id=None,
            binding_alias="inst-1",
            user_id=1,
            requirement_id=None,
            requirement_digest="d2",
            created_by="alice",
        )
        assert b2.binding_id == b1.binding_id  # NULL-agent unique key still replaces

    def test_alias_conflict_detection(self, bindings, creds, user_id, templates):
        _mk_template(templates, "t-user")
        c = _mk_credential(creds, tpl="t-user", owner=user_id, scope="user")
        self._bind(bindings, c.id, alias="dup", agent="AG1")
        assert bindings.has_active_alias_conflict(agent_id="AG1", binding_alias="dup")
        assert bindings.has_active_alias_conflict(agent_id="AG2", binding_alias="dup") is False
        assert bindings.has_active_alias_conflict(
            agent_id="AG1", binding_alias="dup", exclude_binding_id="nope"
        )
        bindings.set_status(self._bind(bindings, c.id, alias="dup2").binding_id, "revoked")
        assert bindings.has_active_alias_conflict(agent_id="AG", binding_alias="dup2") is False

    def test_legacy_requirement_repair_is_idempotent(self, bindings, creds, user_id, templates):
        from octop.infra.credentials.requirements import (
            refresh_skill_bindings,
            skill_requirement_info,
        )

        _mk_template(templates, "legacy")
        credential = _mk_credential(creds, tpl="legacy", owner=user_id, scope="user")
        meta = {
            "mosswork": {"credential_requirements": [{"id": "account", "template_ref": "legacy"}]}
        }
        _, digest, _ = skill_requirement_info(meta, templates, "account")
        row = bindings.create_or_replace(
            credential_db_id=credential.id,
            consumer_type="agent_skill",
            consumer_id="demo",
            agent_id="AG",
            user_id=user_id,
            requirement_id=None,
            requirement_digest=digest,
            binding_alias="manual",
            created_by="alice",
        )
        for _ in range(2):
            assert refresh_skill_bindings(meta, bindings, templates, "AG", "demo") == 0
            current = bindings.get(row.binding_id)
            assert (current.requirement_id, current.status, current.binding_alias) == (
                "account",
                "active",
                "manual",
            )
        assert refresh_skill_bindings({}, bindings, templates, "AG", "demo") == 1
        assert refresh_skill_bindings(meta, bindings, templates, "AG", "demo") == 0
        assert bindings.get(row.binding_id).status == "needs_review"

    def test_each_skill_binding_uses_its_own_template_snapshot(
        self, bindings, creds, user_id, templates
    ):
        from octop.infra.credentials.requirements import (
            refresh_skill_bindings,
            skill_requirement_info,
        )

        declarations = [{"id": name, "template_ref": name} for name in ("service-a", "service-b")]
        meta = {"mosswork": {"credential_requirements": declarations}}
        for item in declarations:
            name = item["id"]
            _mk_template(templates, name)
            credential = _mk_credential(creds, tpl=name, owner=user_id, scope="user")
            _, digest, _ = skill_requirement_info(meta, templates, name)
            bindings.create_or_replace(
                credential_db_id=credential.id,
                consumer_type="agent_skill",
                consumer_id="multi",
                agent_id="AG",
                user_id=user_id,
                requirement_id=name,
                requirement_digest=digest,
                binding_alias=name,
                created_by="alice",
            )
        assert (
            refresh_skill_bindings(
                {**meta, "description": "updated"}, bindings, templates, "AG", "multi"
            )
            == 0
        )
        declarations.pop()
        assert refresh_skill_bindings(meta, bindings, templates, "AG", "multi") == 2

    def test_needs_review_and_revoke_cascades(self, bindings, creds, user_id, templates):
        _mk_template(templates, "t-user")
        _mk_template(templates, "t-other")
        c = _mk_credential(creds, tpl="t-user", owner=user_id, scope="user")
        row = self._bind(bindings, c.id)
        assert bindings.mark_needs_review_if_unchanged(row.binding_id, "stale") == 0
        assert bindings.mark_needs_review_if_unchanged(row.binding_id, row.requirement_digest) == 1
        assert bindings.get(row.binding_id).status == "needs_review"
        # by template
        bindings.set_status(row.binding_id, "active")
        assert bindings.mark_needs_review_by_template("t-user") == 1
        assert bindings.get(row.binding_id).status == "needs_review"
        assert bindings.mark_needs_review_by_template("t-other") == 0
        # revoke cascade from credential
        assert bindings.revoke_active_by_credential(c.id) == 1
        assert bindings.get(row.binding_id).status == "revoked"
        assert bindings.mark_needs_review_by_credential(c.id) == 0
