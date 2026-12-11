BEGIN;
ALTER TABLE credential_bindings RENAME TO old_credential_bindings;
DROP INDEX IF EXISTS credential_bindings_agent;
DROP INDEX IF EXISTS credential_bindings_cred;
CREATE TABLE IF NOT EXISTS credential_bindings (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  binding_id TEXT NOT NULL UNIQUE,
  credential_id INTEGER NOT NULL,
  consumer_type TEXT NOT NULL CHECK (consumer_type IN ('agent_skill','cron_job','connector_instance')),
  consumer_id TEXT NOT NULL,
  agent_id TEXT,
  user_id INTEGER NOT NULL,
  requirement_id TEXT,
  requirement_digest TEXT NOT NULL,
  binding_alias TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','needs_review','revoked')),
  created_by TEXT NOT NULL,
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL,
  scope_key TEXT NOT NULL DEFAULT '',
  valid_until BIGINT,
  UNIQUE (user_id, consumer_type, consumer_id, agent_id, binding_alias, scope_key)
);
CREATE INDEX IF NOT EXISTS credential_bindings_agent ON credential_bindings(agent_id, status);
CREATE INDEX IF NOT EXISTS credential_bindings_cred ON credential_bindings(credential_id, status);

INSERT INTO credential_bindings SELECT old_credential_bindings.*, '', NULL FROM old_credential_bindings;
DROP TABLE old_credential_bindings;
ALTER TABLE credentials ADD COLUMN task_only INTEGER NOT NULL DEFAULT 0;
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
  secret_blob BLOB NOT NULL,
  expires_at BIGINT,
  PRIMARY KEY (user_id,agent_id,server_name,digest,scope_key)
);
UPDATE _schema_version SET version = 39;
COMMIT;
