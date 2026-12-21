-- One current source revision per document. Claim tokens fence late workers.
CREATE TABLE IF NOT EXISTS knowledge_document_sources (
    document_id TEXT PRIMARY KEY REFERENCES knowledge_documents(document_id) ON DELETE CASCADE,
    manifest_json TEXT NOT NULL,
    revision TEXT NOT NULL,
    claim_token TEXT NOT NULL DEFAULT '',
    lease_until BIGINT NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS knowledge_index_profiles (
    kb_id TEXT PRIMARY KEY REFERENCES knowledge_bases(knowledge_base_id) ON DELETE CASCADE,
    profile TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS knowledge_document_chunks (
    document_id TEXT NOT NULL REFERENCES knowledge_document_sources(document_id) ON DELETE CASCADE,
    revision TEXT NOT NULL,
    ordinal INTEGER NOT NULL,
    content TEXT NOT NULL,
    embedding BYTEA NOT NULL,
    PRIMARY KEY (document_id, ordinal)
);

CREATE INDEX IF NOT EXISTS idx_knowledge_documents_index_queue
    ON knowledge_documents(status, updated_at) WHERE is_dir = 0;

UPDATE _schema_version SET version = 51;
