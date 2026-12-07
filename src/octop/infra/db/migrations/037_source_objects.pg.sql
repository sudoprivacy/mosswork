CREATE TABLE IF NOT EXISTS source_object_budget (
    id INTEGER PRIMARY KEY CHECK (id=1),
    used_bytes BIGINT NOT NULL DEFAULT 0 CHECK (used_bytes BETWEEN 0 AND 1073741824),
    object_count INTEGER NOT NULL DEFAULT 0 CHECK (object_count BETWEEN 0 AND 65536)
);
CREATE TABLE IF NOT EXISTS source_objects (
    sha256 TEXT PRIMARY KEY CHECK (length(sha256)=64),
    content BYTEA NOT NULL CHECK (length(content)<=67108864)
);
CREATE TABLE IF NOT EXISTS source_node_shards (
    user_id BIGINT NOT NULL REFERENCES resource_source_heads(user_id) ON DELETE CASCADE,
    node_id TEXT NOT NULL,
    round_id TEXT NOT NULL,
    digest TEXT NOT NULL,
    PRIMARY KEY(user_id,node_id)
);
CREATE TABLE IF NOT EXISTS source_package_owners (
    package_id TEXT PRIMARY KEY REFERENCES skill_packages(skill_package_id) ON DELETE CASCADE,
    node_id TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS source_draft_editors (
    user_id BIGINT PRIMARY KEY REFERENCES resource_source_heads(user_id) ON DELETE CASCADE,
    node_id TEXT NOT NULL,
    incarnation TEXT NOT NULL
);
UPDATE resource_source_heads SET dirty_revision=dirty_revision+1
WHERE NOT EXISTS (SELECT 1 FROM source_object_budget WHERE id=1);
INSERT INTO source_object_budget(id) VALUES(1) ON CONFLICT(id) DO NOTHING;
UPDATE _schema_version SET version = 37;
