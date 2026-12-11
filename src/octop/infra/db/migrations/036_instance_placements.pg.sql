CREATE TABLE IF NOT EXISTS execution_placements (
    agent_id TEXT PRIMARY KEY REFERENCES agents(agent_id) ON DELETE CASCADE,
    instance_id BIGINT NOT NULL UNIQUE,
    user_id BIGINT NOT NULL,
    node_id TEXT NOT NULL,
    volume_name TEXT UNIQUE,
    version BIGINT NOT NULL CHECK (version > 0),
    state TEXT NOT NULL CHECK (state IN ('active','frozen'))
);
CREATE INDEX IF NOT EXISTS execution_placements_node ON execution_placements(node_id,user_id);
CREATE TABLE IF NOT EXISTS execution_run_placements (
    run_id TEXT PRIMARY KEY REFERENCES execution_runs(run_id) ON DELETE CASCADE,
    instance_id BIGINT NOT NULL,
    placement_version BIGINT NOT NULL
);
UPDATE _schema_version SET version = 36;
