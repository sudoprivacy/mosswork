CREATE TABLE IF NOT EXISTS managed_agent_placements (
    agent_row_id BIGINT PRIMARY KEY REFERENCES agents(id) ON DELETE RESTRICT
);
INSERT INTO managed_agent_placements (agent_row_id)
SELECT DISTINCT a.id FROM retained_session_projections p JOIN agents a ON a.agent_id = p.agent_id
ON CONFLICT (agent_row_id) DO NOTHING;
CREATE INDEX IF NOT EXISTS idx_threads_dashboard_member
    ON threads(user_id, last_active DESC, thread_id) WHERE channel_type = 'dashboard';
UPDATE _schema_version SET version = 46;
