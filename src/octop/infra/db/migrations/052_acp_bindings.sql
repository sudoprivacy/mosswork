BEGIN;
CREATE TABLE IF NOT EXISTS acp_agents (
    agent_row_id INTEGER PRIMARY KEY REFERENCES managed_agent_placements(agent_row_id) ON DELETE RESTRICT,
    engine TEXT NOT NULL CHECK (engine IN ('deepagent', 'sudocode')),
    config_home TEXT NOT NULL UNIQUE,
    nexus_binding TEXT UNIQUE CHECK (length(nexus_binding) = 64)
);
CREATE TABLE IF NOT EXISTS acp_sessions (
    thread_id TEXT PRIMARY KEY REFERENCES threads(thread_id) ON DELETE RESTRICT,
    native_session_id TEXT NOT NULL UNIQUE
);
CREATE INDEX IF NOT EXISTS idx_market_template_skills ON market_versions (json_extract(manifest_json, '$.target_template'));
UPDATE _schema_version SET version = 52;
COMMIT;
