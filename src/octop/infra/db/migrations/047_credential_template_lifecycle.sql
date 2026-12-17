ALTER TABLE credential_templates ADD COLUMN deleted_at BIGINT;
ALTER TABLE credential_templates ADD COLUMN revision INTEGER NOT NULL DEFAULT 1;
CREATE INDEX IF NOT EXISTS credentials_template ON credentials(template_id);
UPDATE _schema_version SET version = 47;
