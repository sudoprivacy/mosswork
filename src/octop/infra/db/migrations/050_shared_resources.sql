BEGIN;
CREATE TABLE shared_budget_copy (
    id INTEGER PRIMARY KEY CHECK (id=1),
    used_bytes INTEGER NOT NULL DEFAULT 0 CHECK (used_bytes >= 0),
    object_count INTEGER NOT NULL DEFAULT 0 CHECK (object_count >= 0)
);
INSERT INTO shared_budget_copy SELECT id,used_bytes,object_count FROM source_object_budget;
DROP TABLE source_object_budget;
ALTER TABLE shared_budget_copy RENAME TO source_object_budget;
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
COMMIT;
