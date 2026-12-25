"""Gated PostgreSQL control-plane integration tests.

Set ``MOSSWORK_TEST_DATABASE_URL`` to a **dedicated** database (tests DROP SCHEMA public).
Example::

    export MOSSWORK_TEST_DATABASE_URL='postgresql://postgres:postgres@127.0.0.1:15432/mosswork_test'

Avoid pointing at a shared app DB (locks from other sessions will hang resets).
Without the env var these tests are skipped — default CI stays SQLite-only.
"""

from __future__ import annotations

import os
import shutil
import uuid
from pathlib import Path
from urllib.parse import urlparse

import pytest

from tests.support.postgresql import requires_postgresql
from tests.support.product_schema import SCHEMA_HEAD


def _conninfo() -> str:
    return os.environ["MOSSWORK_TEST_DATABASE_URL"]


def _reset_public_schema(pool: object) -> None:
    with pool.connect() as conn:  # type: ignore[attr-defined]
        conn.execute("DROP SCHEMA public CASCADE")
        conn.execute("CREATE SCHEMA public")
        conn.execute("GRANT ALL ON SCHEMA public TO CURRENT_USER")
        conn.execute("COMMIT")


def _pg_payload_from_url(url: str) -> dict[str, object]:
    parsed = urlparse(url)
    return {
        "driver": "postgresql",
        "host": parsed.hostname or "127.0.0.1",
        "port": parsed.port or 5432,
        "database": (parsed.path or "/mosswork").lstrip("/") or "mosswork",
        "user": parsed.username or "postgres",
        "password": parsed.password or "",
        "url": url,
    }


@requires_postgresql
@pytest.mark.postgresql
@pytest.mark.parametrize("history", ["045", "main-046", "credential-046"])
def test_pg_migrate_and_user_roundtrip(monkeypatch: pytest.MonkeyPatch, history: str) -> None:
    from octop.infra.db import migrate
    from octop.infra.db.pool import PostgresPool
    from octop.infra.db.repos.agents import AgentRepo
    from octop.infra.db.repos.threads import ThreadRepo
    from octop.infra.db.repos.users import UserRepo

    pool = PostgresPool(_conninfo())
    try:
        _reset_public_schema(pool)
        steps = migrate._discover("postgresql")
        previous = [(version, path) for version, path in steps if version <= 45]
        with monkeypatch.context() as old_schema:
            old_schema.setattr(migrate, "_discover", lambda dialect: previous)
            migrate.run_migrations(pool)
        repo = UserRepo(pool)
        username = f"pg_tester_{uuid.uuid4().hex[:8]}"
        # v045 predates the site default introduced by v049.
        uid = repo.create(
            username=username, password_hash="x", role="user", expert_access_mode="legacy"
        )
        row = repo.get(uid)
        assert row is not None
        assert row.username == username

        agents = AgentRepo(pool)
        agents.create(agent_id="local", name="Local", user_id=uid)
        agents.create(agent_id="existing", name="Existing managed", user_id=uid)
        ThreadRepo(pool).insert(
            thread_id="existing-thread",
            agent_id="existing",
            user_id=uid,
            channel_type="dashboard",
            session_key="existing-session",
        )
        with pool.transaction() as conn:
            assert conn.execute("SELECT version FROM _schema_version").fetchone()[0] == 45
            conn.execute(
                """INSERT INTO retained_session_projections
                (thread_id,agent_id,authority_id,organization_id,owner_id,application_session_id,
                 native_agent_id,durable_session_id,repository_path,created_at)
                VALUES ('existing-thread','existing','authority','org','owner','app-session',
                        'native-agent','original-native-session','/workspace',1)"""
            )
            conn.execute(
                "INSERT INTO credential_templates (template_id,owner_type,name_json,kind,"
                "created_by,created_at,updated_at) VALUES ('kept','user','{}','http_basic','1',1,1)"
            )
            if history != "045":
                version = 46 if history == "main-046" else 47
                migrate._apply_postgresql_migration(conn, dict(steps)[version].read_text("utf-8"))
                if history == "credential-046":
                    conn.execute("UPDATE _schema_version SET version = 46")
                    conn.execute("UPDATE credential_templates SET deleted_at = 123, revision = 7")

        migrate.run_migrations(pool)
        assert agents.managed_agent_ids() == {"existing"}
        agents.create(agent_id="new", name="New managed", user_id=uid, execution_backend="managed")
        migrate.run_migrations(pool)
        assert agents.managed_agent_ids() == {"existing", "new"}
        with pool.connect() as conn:
            assert conn.execute("SELECT version FROM _schema_version").fetchone()[0] == SCHEMA_HEAD
            template = conn.execute(
                "SELECT deleted_at, revision FROM credential_templates WHERE template_id = 'kept'"
            ).fetchone()
            expected = (123, 7) if history == "credential-046" else (None, 1)
            assert (template["deleted_at"], template["revision"]) == expected
            original = conn.execute(
                "SELECT durable_session_id FROM retained_session_projections WHERE thread_id = ?",
                ("existing-thread",),
            ).fetchone()
            assert original["durable_session_id"] == "original-native-session"

        from octop.infra.db.repos.acp import AcpPlacement, AcpRepo

        agents.create(
            agent_id="scode",
            name="SudoCode",
            user_id=uid,
            execution_backend="managed",
            acp_placement=AcpPlacement("/test/profile"),
        )
        ThreadRepo(pool).insert(
            thread_id="chat",
            agent_id="scode",
            user_id=uid,
            channel_type="dashboard",
            session_key="chat-key",
        )
        native = AcpRepo(pool)
        assert native.resolve("scode", "chat", uid).session_id is None
        native.bind("scode", "chat", uid, "first", placement=AcpPlacement("/test/profile"))
        with pytest.raises(PermissionError):
            native.bind(
                "scode", "chat", uid, "replacement", placement=AcpPlacement("/test/profile")
            )
        assert native.resolve("scode", "chat", uid).session_id == "first"
    finally:
        pool.close()


@requires_postgresql
@pytest.mark.postgresql
def test_pg_credential_template_dependency_counts() -> None:
    from octop.infra.db.migrate import run_migrations
    from octop.infra.db.pool import PostgresPool
    from octop.infra.db.repos._base import now_ts
    from octop.infra.db.repos.credentials import CredentialTemplateRepo

    pool = PostgresPool(_conninfo())
    try:
        _reset_public_schema(pool)
        run_migrations(pool)
        template_id = f"pg-credential-template-{uuid.uuid4().hex}"
        now = now_ts()
        with pool.transaction() as conn:
            for request_id, consumer_id in (
                ("request-normal", "orders"),
                ("request-mcp", "mcp:orders"),
            ):
                conn.execute(
                    "INSERT INTO credential_requests "
                    "(request_id,user_id,agent_id,thread_id,scope_key,call_id,consumer_id,"
                    "requirement_id,template_id,template_version,digest,expires_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        request_id,
                        1,
                        "agent",
                        "thread",
                        "",
                        request_id,
                        consumer_id,
                        "requirement",
                        template_id,
                        1,
                        "digest",
                        now + 3600,
                    ),
                )

        assert CredentialTemplateRepo(pool).dependencies(template_id) == {"requests": 1}
    finally:
        pool.close()


@requires_postgresql
@pytest.mark.postgresql
def test_pg_control_plane_repo_smoke() -> None:
    """Exercise the main control-plane repos on a live PG schema."""
    from octop.infra.db.migrate import run_migrations
    from octop.infra.db.pool import PostgresPool
    from octop.infra.db.repos.agents import AgentRepo
    from octop.infra.db.repos.channels import ChannelRepo
    from octop.infra.db.repos.cron import CronJobRepo
    from octop.infra.db.repos.providers import ProviderRepo
    from octop.infra.db.repos.sessions import SessionRepo
    from octop.infra.db.repos.threads import ThreadRepo
    from octop.infra.db.repos.users import UserRepo
    from octop.infra.gateway.threads import ThreadRegistry
    from octop.infra.utils.ulid import new_ulid

    pool = PostgresPool(_conninfo())
    try:
        _reset_public_schema(pool)
        run_migrations(pool)

        users = UserRepo(pool)
        uid = users.create(username=f"u_{uuid.uuid4().hex[:8]}", password_hash="h", role="admin")
        aid = new_ulid()
        AgentRepo(pool).create(agent_id=aid, user_id=uid, name="bot")
        assert AgentRepo(pool).get(aid) is not None

        cid = new_ulid()
        ChannelRepo(pool).create(
            channel_id=cid,
            agent_id=aid,
            user_id=uid,
            kind="slack",
            name="main",
            config_json="{}",
        )
        assert ChannelRepo(pool).get(cid) is not None

        sk = ThreadRegistry.dashboard_key(agent_id=aid, user_id=uid)
        tid = f"thr_{uuid.uuid4().hex[:10]}"
        ThreadRepo(pool).insert(
            thread_id=tid,
            agent_id=aid,
            user_id=uid,
            channel_type="dashboard",
            session_key=sk,
        )
        SessionRepo(pool).upsert(
            session_key=sk,
            agent_id=aid,
            user_id=uid,
            channel_type="dashboard",
            chat_type="dm",
            thread_id=tid,
        )
        assert SessionRepo(pool).get(sk) is not None
        assert ThreadRepo(pool).get(tid) is not None

        cron_id = new_ulid()
        CronJobRepo(pool).create(
            cron_id=cron_id,
            agent_id=aid,
            user_id=uid,
            trigger="0 9 * * *",
            prompt="ping",
            session_key=sk,
        )
        assert CronJobRepo(pool).get(cron_id) is not None

        ProviderRepo(pool).create(
            name=f"p_{uuid.uuid4().hex[:6]}",
            kind="openai",
            base_url="https://api.openai.com/v1",
            api_key="sk-test",
        )
        assert len(ProviderRepo(pool).list_all()) >= 1
    finally:
        pool.close()


@requires_postgresql
@pytest.mark.postgresql
def test_pg_employee_resource_directory_keeps_selections_and_disabled_accounts() -> None:
    from octop.infra.db.migrate import run_migrations
    from octop.infra.db.pool import PostgresPool
    from octop.infra.db.repos.agents import AgentRepo
    from octop.infra.db.repos.employee_resources import EmployeeResourceRepo
    from octop.infra.db.repos.expert_assignments import ExpertAssignmentRepo
    from octop.infra.db.repos.users import UserRepo

    pool = PostgresPool(_conninfo())
    try:
        _reset_public_schema(pool)
        run_migrations(pool)
        users = UserRepo(pool)
        admin = users.create(username="admin", role="admin")
        employee = users.create(username="Alice", role="user")
        empty = users.create(username="Empty", role="user")
        AgentRepo(pool).create(agent_id="expert", user_id=admin, name="Expert")
        assignments = ExpertAssignmentRepo(pool)
        assignments.set_source(admin, 0, "admin")
        assignments.save(employee, ["expert"], "assigned_only", 0, 1, "admin")
        resources = EmployeeResourceRepo(pool)
        resources.reconcile(employee, "engineering", 7, True)
        with pool.transaction() as conn:
            conn.execute(
                "INSERT INTO employee_skill_assignments(user_id,resource_id) VALUES (?,?)",
                (employee, "package:installed:pdf"),
            )
            conn.execute(
                "INSERT INTO department_resource_pools(scope_id,revision,expert_ids,skill_ids) VALUES (?,1,?,?)",
                ("engineering", '["expert"]', '["package:installed:pdf"]'),
            )
        users.set_disabled(employee, True)
        rows = resources.directory()
        assert [row["id"] for row in rows] == [employee, empty]
        assert rows[0]["expert_ids"] == ["expert"]
        assert rows[0]["skill_ids"] == ["package:installed:pdf"]
        assert rows[0]["disabled"] == 1 and rows[0]["membership_revision"] == 7
        assert rows[1]["expert_ids"] == [] and rows[1]["skill_ids"] == []
        assert rows[1]["scope_id"] is None
        assert resources.pools() == [
            {
                "scope_id": "engineering",
                "revision": 1,
                "expert_ids": ["expert"],
                "skill_ids": ["package:installed:pdf"],
            }
        ]
        assert "password_hash" not in rows[0]
    finally:
        pool.close()


@requires_postgresql
@pytest.mark.postgresql
def test_pg_probe_ok() -> None:
    from octop.config import DatabaseConfig
    from octop.infra.db.probe import probe_database
    from octop.infra.utils.paths import PathLayout

    payload = _pg_payload_from_url(_conninfo())
    cfg = DatabaseConfig(
        driver="postgresql",
        url=str(payload["url"]),
        host=str(payload["host"]),
        port=int(payload["port"]),
        database=str(payload["database"]),
        user=str(payload["user"]),
        password=str(payload["password"]),
    )
    probe_database(cfg, PathLayout(Path("/tmp")))


@requires_postgresql
@pytest.mark.postgresql
def test_pg_backup_roundtrip(tmp_path: Path) -> None:
    if not shutil.which("pg_dump") or not shutil.which("pg_restore"):
        pytest.skip("pg_dump/pg_restore not on PATH")

    from octop.config import DatabaseConfig
    from octop.infra.backup.system_archive import create_system_backup, restore_system_backup
    from octop.infra.db.migrate import run_migrations
    from octop.infra.db.pool import PostgresPool
    from octop.infra.db.repos.users import UserRepo
    from octop.infra.utils.paths import PathLayout

    conninfo = _conninfo()
    payload = _pg_payload_from_url(conninfo)
    db_config = DatabaseConfig(
        driver="postgresql",
        url=conninfo,
        host=str(payload["host"]),
        port=int(payload["port"]),
        database=str(payload["database"]),
        user=str(payload["user"]),
        password=str(payload["password"]),
    )
    pool = PostgresPool(conninfo)
    try:
        _reset_public_schema(pool)
        run_migrations(pool)
        repo = UserRepo(pool)
        username = f"pg_bak_{uuid.uuid4().hex[:8]}"
        repo.create(username=username, password_hash="x", role="user")

        layout = PathLayout(tmp_path / ".mosswork")
        layout.root.mkdir(parents=True, exist_ok=True)
        layout.config.write_text('{"port": 8088}', encoding="utf-8")

        class Row:
            agent_id = "agent01"
            name = "Test"

        archive = tmp_path / "pg-backup.tar.gz"
        create_system_backup(
            paths=layout,
            agent_rows=[Row()],
            pool=pool,
            db_config=db_config,
            dest=archive,
        )

        _reset_public_schema(pool)
        run_migrations(pool)
        result = restore_system_backup(
            archive,
            paths=layout,
            pool=pool,
            db_config=db_config,
            restore_config=False,
        )
        assert result["database_driver"] == "postgresql"
        found = repo.get_by_username(username)
        assert found is not None
    finally:
        pool.close()


@requires_postgresql
@pytest.mark.postgresql
@pytest.mark.asyncio
async def test_setup_database_postgresql_bind(tmp_mosswork_home: Path) -> None:
    """Wizard: probe + bind live PostgreSQL, then create admin."""
    from octop.infra.db.pool import PostgresPool
    from octop.infra.setup.password_file import read_password
    from tests.support.app import mosswork_client

    pool = PostgresPool(_conninfo())
    try:
        _reset_public_schema(pool)
    finally:
        pool.close()

    payload = _pg_payload_from_url(_conninfo())
    async with mosswork_client(tmp_mosswork_home, bind_database=False) as (client, srv):
        assert srv.database_bound is False

        probed = await client.post("/api/setup/test-database", json=payload)
        assert probed.status_code == 200, probed.text
        assert probed.json()["ok"] is True

        bound = await client.post("/api/setup/database", json=payload)
        assert bound.status_code == 200, bound.text
        body = bound.json()
        assert body["ok"] is True
        assert body["driver"] == "postgresql"
        assert srv.database_bound is True

        status = await client.get("/api/setup/status")
        assert status.json()["database_bound"] is True
        assert status.json()["database_driver"] == "postgresql"

        pw = read_password(tmp_mosswork_home.parent)
        assert pw is not None
        verified = await client.post("/api/setup/verify-password", json={"password": pw})
        assert verified.status_code == 200, verified.text
        tok = verified.json()["wizard_token"]

        created = await client.post(
            "/api/setup/initial-admin",
            json={"username": "admin", "password": "AdminPass1", "display_name": "Admin"},
            headers={"Authorization": f"Bearer {tok}"},
        )
        assert created.status_code in (200, 201), created.text
        assert srv.user_manager is not None
        assert srv.user_manager.count() == 1


@requires_postgresql
@pytest.mark.postgresql
def test_pg_knowledge_base_max_documents_schema_and_crud() -> None:
    """Ensure PostgreSQL fresh migration includes max_documents on knowledge_bases and CRUD works."""
    from octop.infra.db.migrate import run_migrations
    from octop.infra.db.pool import PostgresPool
    from octop.infra.db.repos.knowledge import KnowledgeRepo
    from octop.infra.db.repos.users import UserRepo

    pool = PostgresPool(_conninfo())
    try:
        _reset_public_schema(pool)
        run_migrations(pool)

        # 1. Assert schema column exists in information_schema
        with pool.connect() as conn:
            cursor = conn.execute(
                """
                SELECT column_name, data_type, column_default
                FROM information_schema.columns
                WHERE table_name = 'knowledge_bases' AND column_name = 'max_documents';
                """
            )
            col = cursor.fetchone()
            assert col is not None, (
                "max_documents column missing from knowledge_bases in PostgreSQL"
            )
            assert col[1] == "integer"
            assert "100" in str(col[2])

        # 2. Assert repo can insert and retrieve knowledge base with default max_documents
        users = UserRepo(pool)
        uid = users.create(
            username=f"kb_user_{uuid.uuid4().hex[:8]}", password_hash="h", role="admin"
        )
        repo = KnowledgeRepo(pool)
        kb_default = repo.create_base(
            owner_user_id=uid,
            name="Default Limit Base",
        )
        assert kb_default.max_documents == 100

        # 3. Assert repo can insert with explicit max_documents
        kb_custom = repo.create_base(
            owner_user_id=uid,
            name="Custom Limit Base",
            max_documents=50,
        )
        assert kb_custom.max_documents == 50

        # 4. Assert update_base works with max_documents
        repo.update_base(kb_custom.id, max_documents=200)
        fetched = repo.get_base(kb_custom.id)
        assert fetched is not None
        assert fetched.max_documents == 200
    finally:
        pool.close()


@requires_postgresql
@pytest.mark.postgresql
@pytest.mark.parametrize("pilot", [49, 50, 51])
def test_pg_acp_pilot_upgrade(monkeypatch, pilot):
    from octop.infra.db.pool import PostgresPool
    from tests.unit.db.test_acp_upgrade import check_pilot_upgrade

    pool = PostgresPool(_conninfo())
    try:
        _reset_public_schema(pool)
        check_pilot_upgrade(pool, monkeypatch, pilot)
    finally:
        pool.close()
