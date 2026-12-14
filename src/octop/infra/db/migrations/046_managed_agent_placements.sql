BEGIN;
CREATE TABLE IF NOT EXISTS managed_agent_placements (
    agent_row_id INTEGER PRIMARY KEY REFERENCES agents(id) ON DELETE RESTRICT
);
INSERT OR IGNORE INTO managed_agent_placements (agent_row_id)
SELECT DISTINCT a.id FROM retained_session_projections p JOIN agents a ON a.agent_id = p.agent_id;
CREATE INDEX IF NOT EXISTS idx_threads_dashboard_member
    ON threads(user_id, last_active DESC, thread_id) WHERE channel_type = 'dashboard';
UPDATE _schema_version SET version = 46;
COMMIT;
