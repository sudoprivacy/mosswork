ALTER TABLE execution_node_capacity ADD COLUMN IF NOT EXISTS tasks_per_sandbox BIGINT NOT NULL DEFAULT 1;
ALTER TABLE execution_node_capacity ADD COLUMN IF NOT EXISTS sandbox_memory_bytes BIGINT NOT NULL DEFAULT 268435456;
UPDATE _schema_version SET version = 48;
