"""Postgres restore must never turn a failed transaction into success."""

from pathlib import Path
from subprocess import CompletedProcess

import pytest

from octop.infra.backup.pg_dump import restore_postgres
from octop.infra.errors import MossworkError


@pytest.mark.parametrize("code", [1, 2, -9])
def test_restore_rejects_every_failure(monkeypatch, tmp_path: Path, code: int):
    monkeypatch.setattr("octop.infra.backup.pg_dump._require_tool", lambda name: name)

    def run(command, **kwargs):
        assert "--single-transaction" in command
        assert "--exit-on-error" in command
        return CompletedProcess(command, code, "", "permission denied for schema public")

    monkeypatch.setattr("octop.infra.backup.pg_dump.subprocess.run", run)
    with pytest.raises(MossworkError, match="permission denied"):
        restore_postgres("test-database", tmp_path / "backup.dump")


def test_real_postgres_restore_rolls_back_on_error(tmp_path: Path):
    import os
    import uuid

    import psycopg
    from psycopg import sql
    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    from octop.infra.backup.pg_dump import dump_postgres

    admin_url = os.environ.get("MOSSWORK_IM_TEST_DATABASE_URL")
    if not admin_url:
        pytest.skip("dedicated temporary PostgreSQL admin URL required")
    name = "mosswork_restore_test_" + uuid.uuid4().hex[:12]
    with psycopg.connect(admin_url, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    params = conninfo_to_dict(admin_url)
    params["dbname"] = name
    conninfo = make_conninfo(**params)
    try:
        with psycopg.connect(conninfo) as conn:
            conn.execute("CREATE TABLE proof (id integer PRIMARY KEY, text_value text)")
            conn.execute("INSERT INTO proof VALUES (1, 'archived')")
        dump = tmp_path / "backup.dump"
        dump_postgres(conninfo, dump)
        with psycopg.connect(conninfo) as conn:
            conn.execute("UPDATE proof SET text_value='current'")
        with pytest.raises(MossworkError):
            restore_postgres(
                make_conninfo(conninfo, options="-c default_transaction_read_only=on"), dump
            )
        with psycopg.connect(conninfo) as conn:
            assert conn.execute("SELECT text_value FROM proof").fetchone()[0] == "current"
        restore_postgres(conninfo, dump)
        with psycopg.connect(conninfo) as conn:
            assert conn.execute("SELECT text_value FROM proof").fetchone()[0] == "archived"
    finally:
        with psycopg.connect(admin_url, autocommit=True) as admin:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


@pytest.mark.parametrize("include_chats", [False, True])
@pytest.mark.parametrize("legacy", [False, True], ids=["current", "v019"])
def test_real_postgres_company_archive_relations(tmp_path, include_chats, legacy, monkeypatch):
    import json
    import os
    import uuid

    import psycopg
    from psycopg import sql
    from psycopg.conninfo import conninfo_to_dict, make_conninfo

    from octop.config import DatabaseConfig, MossworkConfig
    from octop.infra.backup.system_archive import create_system_backup, restore_system_backup
    from octop.infra.db import migrate
    from octop.infra.db.migrate import run_migrations
    from octop.infra.db.pool import PostgresPool
    from octop.infra.db.repos.company_runtime import CompanyRuntimeRepo
    from octop.infra.db.services import build_shared_services
    from octop.infra.utils.paths import PathLayout

    admin_url = os.environ.get("MOSSWORK_IM_TEST_DATABASE_URL")
    if not admin_url:
        pytest.skip("dedicated temporary PostgreSQL admin URL required")
    name = "mosswork_archive_test_" + uuid.uuid4().hex[:12]
    with psycopg.connect(admin_url, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    params = conninfo_to_dict(admin_url)
    params["dbname"] = name
    dsn = make_conninfo(**params)
    pool = PostgresPool(dsn)
    try:
        with monkeypatch.context() as source:
            if legacy:
                steps = [step for step in migrate._discover("postgresql") if step[0] <= 48]
                source.setattr(migrate, "_discover", lambda dialect: steps)
            run_migrations(pool)
        paths = PathLayout(tmp_path)
        services = build_shared_services(db=pool, paths=paths, config=MossworkConfig())
        owner = services.user_repo.create(
            username="employee", role="user", expert_access_mode="legacy"
        )
        if not include_chats:
            services.settings_repo.set("execution.workers", "{}")
        services.settings_repo.set("archive_test", "archived")
        services.agent_repo.create(agent_id="expert", user_id=owner, name="Expert")
        if legacy:
            publisher = services.user_repo.create(username="publisher", role="admin")
            for expert in ("preserved-expert", "archive-expert"):
                services.agent_repo.create(
                    agent_id=expert, user_id=publisher, name=expert, kind="expert"
                )
            with pool.transaction() as conn:
                conn.execute("UPDATE expert_assignment_source SET source_user_id=?", (publisher,))
                conn.execute(
                    "INSERT INTO expert_assignments VALUES (?, 'archive-expert')", (owner,)
                )
        services.thread_repo.insert(
            thread_id="thread",
            agent_id="expert",
            user_id=owner,
            channel_type="dashboard",
            session_key="thread",
            last_active=0,
        )
        from moss_memory.storage.backends.postgres import PostgresMemoryBackend

        from octop.infra.db.migrate import initialize_checkpoints

        initialize_checkpoints(pool, dsn)
        PostgresMemoryBackend("agent_expert", dsn).close()
        namespaces = ("moss_memory", "agent_oldexpert", "agent_migrated__old")

        def add_turn(conn, message):
            conn.execute(
                "INSERT INTO moss_memory.raw_events(namespace,id,host,timestamp,event_type,content) "
                "VALUES ('agent_expert',?,'test',now(),'user',?)",
                (message, message),
            )

        with pool.transaction() as conn:
            add_turn(conn, "archived-turn")
            for ns in namespaces[1:]:
                conn.execute(f"CREATE SCHEMA {ns}")
                conn.execute(f"CREATE TABLE {ns}.raw_events(content TEXT)")
                conn.execute(f"INSERT INTO {ns}.raw_events VALUES ('archived-turn')")
        with pool.transaction() as conn:
            conn.execute(
                "INSERT INTO thread_project_bindings(thread_id,owner_user_id,agent_id,project_id,"
                "display_name,created_at,updated_at) VALUES ('thread',?,'expert','proj','local',1,1)",
                (owner,),
            )
            conn.execute(
                "INSERT INTO retained_session_projections VALUES "
                "('thread','expert','auth','org','owner','app','native','durable','/repo',1)"
            )
            conn.execute(
                "INSERT INTO execution_runs(run_id,user_id,agent_id,thread_id,operation,request_key,"
                "request_json,state,created_at,updated_at) VALUES ('r',?,'expert','thread','chat',"
                "'req','review-prompt','completed',1,1)",
                (owner,),
            )
            conn.execute("INSERT INTO execution_events VALUES ('r',1,'answer','review-reply',1)")
            conn.execute(
                "INSERT INTO checkpoints(thread_id,checkpoint_id,checkpoint,metadata) VALUES "
                "('thread','cp','{\"message\":\"review-body\"}','{}')"
            )
            conn.execute(
                "INSERT INTO checkpoint_blobs(thread_id,channel,version,type,blob) "
                "VALUES ('thread','messages','v','bytes',?)",
                (b"review-bytes",),
            )
        repo = CompanyRuntimeRepo(pool)
        repo.acquire(
            task_id="task",
            thread_id="thread",
            owner=owner,
            agent_id="expert",
            device_id="device",
            request={},
            expert={},
            installation_hash="installation",
            recovery_hash="recovery",
        )
        repo.append_event("task", "event", 1, {"kind": "note"})
        repo.put_checkpoint("thread", "", "checkpoint", {"saved": True})
        repo.put_writes("thread", "", "checkpoint", "write", [{"idx": 0, "value": "write"}])
        repo.begin_operation("task", "operation", "hash")
        with pool.connect() as conn:
            conn.execute("INSERT INTO desktop_file_threads VALUES (?)", ("thread",))
        archive = tmp_path / "system.tar.gz"
        config = DatabaseConfig(driver="postgresql", url=dsn)
        create_system_backup(
            paths=paths,
            agent_rows=[],
            pool=pool,
            db_config=config,
            dest=archive,
            include_chats=include_chats,
        )
        # Inspect the actual archive by restoring its dump into an empty schema.
        import tarfile

        from tests.integration.test_postgresql_control_plane import _reset_public_schema

        from octop.infra.backup.chats import capture_chat_tables, restore_preserved_chats

        preserved = capture_chat_tables(pool, tmp_path / "chat-spool.db")
        with tarfile.open(archive) as tar:
            manifest = json.load(tar.extractfile("manifest.json"))
            assert "worker_local_data" not in manifest["external_components"]
            assert not manifest["source_object_backend"]
            if legacy:
                assert manifest["schema_version"] == 48
            dump = next(m for m in tar.getmembers() if m.name.endswith(".dump"))
            unpacked = tmp_path / "database.dump"
            unpacked.write_bytes(tar.extractfile(dump).read())
        with pool.transaction() as conn:
            for ns in namespaces:
                conn.execute(f"DROP SCHEMA {ns} CASCADE")
        _reset_public_schema(pool)
        restore_postgres(dsn, unpacked)
        run_migrations(pool)
        with pool.connect() as conn:
            for ns in namespaces:
                assert conn.execute(f"SELECT COUNT(*) FROM {ns}.raw_events").fetchone()[0] == int(
                    include_chats
                )
        PostgresMemoryBackend("agent_expert", dsn).close()
        with pool.transaction() as conn:
            add_turn(conn, "live-turn")
        with pool.connect() as conn:
            for table in (
                "threads",
                "execution_runs",
                "execution_events",
                "checkpoints",
                "checkpoint_blobs",
                "thread_project_bindings",
                "retained_session_projections",
            ):
                assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == int(
                    include_chats
                )
        if not include_chats:
            assert restore_preserved_chats(pool, preserved)[1] == 0
        repo.transition("task", "completed")
        services.settings_repo.set("archive_test", "live")
        with pool.transaction() as conn:
            conn.execute("UPDATE users SET password_hash='live' WHERE id=?", (owner,))
        if legacy:
            with pool.transaction() as conn:
                conn.execute(
                    "INSERT INTO shared_resource_heads(kind,resource_id) VALUES ('skill_package','live')"
                )
            # Force a failure after both DROP and the legacy COPY data have run.
            with pytest.raises(MossworkError, match="pg_restore failed") as failure:
                restore_postgres(
                    dsn, unpacked, preserve_memory=not include_chats, archive_version=49
                )
            assert "schema versions differ" in str(failure.value.__cause__)
            assert services.settings_repo.get("archive_test") == "live"
            with pool.connect() as conn:
                assert (
                    conn.execute("SELECT resource_id FROM shared_resource_heads").fetchone()[0]
                    == "live"
                )
        if legacy:
            with pool.transaction() as conn:
                conn.execute(
                    "UPDATE expert_assignments SET source_agent_id='preserved-expert' WHERE user_id=?",
                    (owner,),
                )
                conn.execute(
                    "INSERT INTO secrets(k,v,created_at) VALUES ('jwt',?,1) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                    (b"live-secret",),
                )
                conn.execute(
                    "UPDATE users SET permissions='[\"credentials\"]', role_name='employee-role',"
                    " expert_access_mode='assigned_only' WHERE id=?",
                    (owner,),
                )
        if legacy and not include_chats:
            for hook in ("run_migrations", "upsert_users_into_pool"):

                def fail_after_restore(*args):
                    raise RuntimeError("injected restore failure")

                with monkeypatch.context() as failure:
                    failure.setattr(f"octop.infra.backup.system_archive.{hook}", fail_after_restore)
                    with pytest.raises(
                        (RuntimeError, MossworkError), match="injected restore failure"
                    ):
                        restore_system_backup(
                            archive,
                            paths=paths,
                            pool=pool,
                            db_config=config,
                            restore_config=False,
                            preserve_users=True,
                        )
                with psycopg.connect(dsn) as reopened:
                    assert reopened.execute(
                        "SELECT password_hash, permissions, role_name, expert_access_mode FROM users WHERE id=%s",
                        (owner,),
                    ).fetchone() == ("live", ["credentials"], "employee-role", "assigned_only")
                    assert reopened.execute(
                        "SELECT content FROM moss_memory.raw_events"
                    ).fetchall() == [("live-turn",)]
                assert services.settings_repo.get("archive_test") == "live"
                assert not list(paths.root.glob(".restore-recovery-*"))
        result = restore_system_backup(
            archive,
            paths=paths,
            pool=pool,
            db_config=config,
            restore_config=False,
            preserve_users=legacy,
        )
        assert result["schema_version"] == migrate._max_discovered_version("postgresql")
        assert services.user_repo.get(owner).password_hash == ("live" if legacy else None)
        if legacy:
            from octop.infra.db.repos.expert_assignments import ExpertAssignmentRepo

            assignments = ExpertAssignmentRepo(pool)
            assert assignments.granted(owner, "preserved-expert")
            assert not assignments.granted(owner, "archive-expert")
            with pool.connect() as conn:
                row = conn.execute(
                    "SELECT permissions, role_name, expert_access_mode FROM users WHERE id=?",
                    (owner,),
                ).fetchone()
                assert (row[0], row[1], row[2]) == (
                    ["credentials"],
                    "employee-role",
                    "assigned_only",
                )
                assert (
                    bytes(conn.execute("SELECT v FROM secrets WHERE k='jwt'").fetchone()[0])
                    == b"live-secret"
                )
        assert services.settings_repo.get("archive_test") == "archived"
        with pool.connect() as conn:
            assert not conn.execute("SELECT 1 FROM shared_resource_heads").fetchone()
            assert not conn.execute("SELECT 1 FROM knowledge_document_sources").fetchone()
        assert repo.task("task")["status"] == ("running" if include_chats else "completed")
        assert len(repo.events("task")) == 1
        assert repo.checkpoint("thread", "", None)["pending_writes"] == ["write"]
        assert repo.begin_operation("task", "operation", "hash")["status"] == "running"
        with pool.connect() as conn:
            memory = {
                r[0] for r in conn.execute("SELECT content FROM moss_memory.raw_events").fetchall()
            }
            assert memory == ({"archived-turn"} if include_chats else {"live-turn"})
            assert (
                conn.execute("SELECT request_json FROM execution_runs").fetchone()[0]
                == "review-prompt"
            )
            assert (
                conn.execute("SELECT payload FROM execution_events").fetchone()[0] == "review-reply"
            )
            assert conn.execute("SELECT checkpoint FROM checkpoints").fetchone()[0] == {
                "message": "review-body"
            }
            assert (
                conn.execute("SELECT blob FROM checkpoint_blobs").fetchone()[0] == b"review-bytes"
            )
            assert conn.execute("SELECT COUNT(*) FROM desktop_file_threads").fetchone()[0] == 1
        if include_chats:
            # Earlier no-chat archives also contain these schema entries.
            with pool.transaction() as conn:
                add_turn(conn, "keep-target")
                conn.execute("INSERT INTO agent_migrated__old.raw_events VALUES ('keep-target')")
                conn.execute("DROP SCHEMA agent_oldexpert CASCADE")
            restore_postgres(
                dsn, unpacked, preserve_memory=True, archive_version=manifest["schema_version"]
            )
            with pool.connect() as conn:
                assert (
                    conn.execute(
                        "SELECT COUNT(*) FROM moss_memory.raw_events WHERE content='keep-target'"
                    ).fetchone()[0]
                    == 1
                )
                assert (
                    conn.execute(
                        "SELECT COUNT(*) FROM agent_migrated__old.raw_events WHERE content='keep-target'"
                    ).fetchone()[0]
                    == 1
                )
                assert (
                    conn.execute("SELECT COUNT(*) FROM agent_oldexpert.raw_events").fetchone()[0]
                    == 0
                )
    finally:
        pool.close()
        with psycopg.connect(admin_url, autocommit=True) as admin:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))
