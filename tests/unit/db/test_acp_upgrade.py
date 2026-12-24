"""A populated pilot controller must retain the exact agent and session on upgrade."""

import pytest

from octop.infra.db import migrate
from octop.infra.db.pool import SqlitePool
from octop.infra.db.repos.acp import AcpPlacement, AcpRepo


@pytest.mark.parametrize("pilot", [49, 50, 51])
def test_keep_registered_agent_and_original_session(tmp_path, monkeypatch, pilot):
    db = SqlitePool(tmp_path / "db")
    try:
        check_pilot_upgrade(db, monkeypatch, pilot)
    finally:
        db.close()


def check_pilot_upgrade(db, monkeypatch, pilot):
    steps = migrate._discover(db.dialect)
    with monkeypatch.context() as patch:
        patch.setattr(migrate, "_discover", lambda dialect: [(n, p) for n, p in steps if n <= 48])
        migrate.run_migrations(db)
    with db.transaction() as conn:
        conn.execute(
            "CREATE TABLE sudocode_agents (agent_row_id INTEGER PRIMARY KEY, config_home TEXT NOT NULL UNIQUE, nexus_binding TEXT UNIQUE)"
        )
        conn.execute(
            "CREATE TABLE sudocode_sessions (thread_id TEXT PRIMARY KEY, native_session_id TEXT NOT NULL UNIQUE)"
        )
        conn.execute("UPDATE _schema_version SET version=?", (pilot,))
        conn.execute(
            "INSERT INTO users (id, username, password_hash, role, created_at) VALUES (9,'test','!', 'user', 1)"
        )
        conn.execute(
            "INSERT INTO agents (id,agent_id,user_id,name,last_state,created_at,updated_at) VALUES (3,'managed',9,'test','running',1,1)"
        )
        conn.execute("INSERT INTO managed_agent_placements (agent_row_id) VALUES (3)")
        conn.execute(
            "INSERT INTO sudocode_agents (agent_row_id,config_home,nexus_binding) VALUES (3,'/profile',?)",
            ("a" * 64,),
        )
        conn.execute(
            "INSERT INTO threads (thread_id,agent_id,user_id,channel_type,session_key,last_active,created_at) VALUES ('web','managed',9,'dashboard','web',1,1)"
        )
        conn.execute(
            "INSERT INTO sudocode_sessions (thread_id,native_session_id) VALUES ('web','original')"
        )
        if pilot >= 50:
            conn.execute("ALTER TABLE sudocode_agents RENAME TO acp_agents")
            conn.execute("ALTER TABLE sudocode_sessions RENAME TO acp_sessions")
            conn.execute(
                "ALTER TABLE acp_agents ADD COLUMN engine TEXT NOT NULL DEFAULT 'sudocode'"
            )
        if pilot == 51:
            conn.execute(
                "CREATE INDEX idx_market_template_skills ON market_versions ((CAST(manifest_json AS jsonb)->>'target_template'))"
                if db.dialect == "postgresql"
                else "CREATE INDEX idx_market_template_skills ON market_versions (json_extract(manifest_json, '$.target_template'))"
            )
    migrate.run_migrations(db)
    migrate.run_migrations(db)
    assert migrate._current_version(db) >= 52
    assert "new_user_expert_access_mode" in migrate._table_columns(db, "expert_assignment_source")
    for table in ("shared_resource_heads", "knowledge_document_sources"):
        assert migrate._table_exists(db, table)
    result = AcpRepo(db).resolve("managed", "web", 9)
    assert result.placement == AcpPlacement("/profile", "a" * 64, "sudocode")
    assert result.session_id == "original"
    assert not migrate._table_exists(db, "sudocode_agents")
    assert not migrate._table_exists(db, "sudocode_sessions")
