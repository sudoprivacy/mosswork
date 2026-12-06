-- Credential vault: templates, credentials, versions, department links, bindings.
CREATE TABLE IF NOT EXISTS credential_templates (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  template_id TEXT NOT NULL UNIQUE,
  version INTEGER NOT NULL DEFAULT 1,
  owner_type TEXT NOT NULL CHECK (owner_type IN ('user','department','company')),
  name_json TEXT NOT NULL,
  description_json TEXT NOT NULL DEFAULT '{}',
  kind TEXT NOT NULL CHECK (kind IN ('http_basic','api_key_header','bearer_token','oauth2','client_credentials')),
  delivery TEXT NOT NULL DEFAULT 'brokered_http',
  fields_json TEXT NOT NULL DEFAULT '[]',
  target_policy_json TEXT NOT NULL DEFAULT '{}',
  consumer_types_json TEXT NOT NULL DEFAULT '["agent_skill","cron_job"]',
  test_operation_json TEXT,
  rotation_policy_json TEXT,
  status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','deprecated','disabled')),
  created_by TEXT NOT NULL,
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS credentials (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  credential_id TEXT NOT NULL UNIQUE,
  template_id TEXT NOT NULL,
  owner_user_id INTEGER NOT NULL,
  display_name TEXT NOT NULL,
  scope_type TEXT NOT NULL CHECK (scope_type IN ('user','department','company')),
  status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','revoked','expired','deleted')),
  current_version INTEGER NOT NULL DEFAULT 1,
  expires_at INTEGER,
  created_at INTEGER NOT NULL,
  updated_at INTEGER NOT NULL,
  rotated_at INTEGER
);
CREATE INDEX IF NOT EXISTS credentials_owner ON credentials(owner_user_id, status);
CREATE INDEX IF NOT EXISTS credentials_scope ON credentials(scope_type, status);

CREATE TABLE IF NOT EXISTS credential_department_links (
  credential_id INTEGER NOT NULL,
  department_id TEXT NOT NULL,
  PRIMARY KEY (credential_id, department_id)
);
CREATE INDEX IF NOT EXISTS credential_dept_lookup ON credential_department_links(department_id);

CREATE TABLE IF NOT EXISTS credential_versions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  credential_version_id TEXT NOT NULL UNIQUE,
  credential_id INTEGER NOT NULL,
  version INTEGER NOT NULL,
  secret_blob BLOB NOT NULL,
  fingerprint TEXT NOT NULL,
  created_by TEXT NOT NULL,
  created_at INTEGER NOT NULL,
  retired_at INTEGER,
  UNIQUE (credential_id, version)
);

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
  UNIQUE (consumer_type, consumer_id, agent_id, binding_alias)
);
CREATE INDEX IF NOT EXISTS credential_bindings_agent ON credential_bindings(agent_id, status);
CREATE INDEX IF NOT EXISTS credential_bindings_cred ON credential_bindings(credential_id, status);

ALTER TABLE cron_jobs ADD COLUMN credential_binding_ids TEXT NOT NULL DEFAULT '[]';
ALTER TABLE connectors ADD COLUMN credential_ref TEXT;
UPDATE _schema_version SET version = 35;
