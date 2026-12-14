BEGIN;
CREATE TABLE IF NOT EXISTS managed_agent_placements (
    agent_row_id INTEGER PRIMARY KEY REFERENCES agents(id) ON DELETE RESTRICT
);
INSERT OR IGNORE INTO managed_agent_placements (agent_row_id)
SELECT DISTINCT a.id FROM retained_session_projections p JOIN agents a ON a.agent_id = p.agent_id;
UPDATE _schema_version SET version = 46;
COMMIT;
