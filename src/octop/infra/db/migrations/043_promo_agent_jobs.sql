BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS promo_agent_jobs (
  user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
  agent_id TEXT NOT NULL UNIQUE,
  available_at BIGINT NOT NULL,
  attempt INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_promo_agent_jobs_due ON promo_agent_jobs(available_at, user_id);

UPDATE _schema_version SET version = 43;
COMMIT;
