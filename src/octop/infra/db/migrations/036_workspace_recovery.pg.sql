CREATE TABLE IF NOT EXISTS execution_workspace_recoveries (
    recovery_id TEXT PRIMARY KEY,
    instance_id BIGINT NOT NULL,
    source_version BIGINT NOT NULL,
    source_node TEXT NOT NULL,
    target_node TEXT NOT NULL,
    evidence TEXT NOT NULL,
    recorded_at BIGINT NOT NULL,
    UNIQUE(instance_id, source_version)
);
CREATE TABLE IF NOT EXISTS execution_node_capacity (
    node_id TEXT PRIMARY KEY REFERENCES execution_nodes(node_id),
    running_slots BIGINT NOT NULL CHECK(running_slots > 0),
    sandbox_slots BIGINT NOT NULL CHECK(sandbox_slots > 0)
);
UPDATE _schema_version SET version = 36;
