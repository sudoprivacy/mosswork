ALTER TABLE credential_bindings DROP CONSTRAINT IF EXISTS credential_bindings_consumer_type_consumer_id_agent_id_bind_key;
ALTER TABLE credential_bindings ADD COLUMN IF NOT EXISTS scope_key TEXT NOT NULL DEFAULT '';
ALTER TABLE credential_bindings ADD COLUMN IF NOT EXISTS valid_until BIGINT;
CREATE UNIQUE INDEX IF NOT EXISTS credential_binding_identity ON credential_bindings(user_id, consumer_type, consumer_id, agent_id, binding_alias, scope_key);
ALTER TABLE credentials ADD COLUMN IF NOT EXISTS task_only INTEGER NOT NULL DEFAULT 0;
CREATE TABLE IF NOT EXISTS credential_requests (
  request_id TEXT PRIMARY KEY,
  user_id INTEGER NOT NULL,
  agent_id TEXT NOT NULL,
  thread_id TEXT NOT NULL,
  scope_key TEXT NOT NULL,
  call_id TEXT NOT NULL,
  consumer_id TEXT NOT NULL,
  requirement_id TEXT NOT NULL,
  template_id TEXT NOT NULL,
  template_version INTEGER NOT NULL,
  digest TEXT NOT NULL,
  expires_at BIGINT NOT NULL,
  status TEXT NOT NULL DEFAULT 'pending',
  closed INTEGER NOT NULL DEFAULT 0,
  UNIQUE(user_id, agent_id, thread_id, scope_key, call_id, consumer_id, requirement_id)
);
CREATE TABLE IF NOT EXISTS connector_dialog_grants (
  user_id INTEGER NOT NULL,
  agent_id TEXT NOT NULL,
  server_name TEXT NOT NULL,
  digest TEXT NOT NULL,
  scope_key TEXT NOT NULL,
  secret_blob BYTEA NOT NULL,
  expires_at BIGINT,
  PRIMARY KEY (user_id,agent_id,server_name,digest,scope_key)
);
UPDATE _schema_version SET version = 39;
