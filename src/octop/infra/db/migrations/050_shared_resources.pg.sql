ALTER TABLE source_object_budget DROP CONSTRAINT IF EXISTS source_object_budget_used_bytes_check;
ALTER TABLE source_object_budget DROP CONSTRAINT IF EXISTS source_object_budget_object_count_check;
ALTER TABLE source_object_budget ADD CONSTRAINT source_object_budget_used_bytes_check CHECK (used_bytes >= 0);
ALTER TABLE source_object_budget ADD CONSTRAINT source_object_budget_object_count_check CHECK (object_count >= 0);
CREATE TABLE IF NOT EXISTS shared_resource_versions (
    version TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    resource_id TEXT NOT NULL,
    manifest TEXT NOT NULL,
    created_at BIGINT NOT NULL
);
CREATE TABLE IF NOT EXISTS shared_resource_heads (
    kind TEXT NOT NULL,
    resource_id TEXT NOT NULL,
    version TEXT REFERENCES shared_resource_versions(version),
    PRIMARY KEY(kind, resource_id)
);
UPDATE _schema_version SET version = 50;
