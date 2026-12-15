ALTER TABLE credentials ADD COLUMN IF NOT EXISTS manual_rotated_at BIGINT;

-- OAuth2 refresh and callback also wrote rotated_at before this migration.
UPDATE credentials SET manual_rotated_at = rotated_at
WHERE manual_rotated_at IS NULL AND rotated_at IS NOT NULL
  AND template_id IN (SELECT template_id FROM credential_templates WHERE kind <> 'oauth2');

CREATE TABLE IF NOT EXISTS credential_rotation_reminders (
  credential_id TEXT NOT NULL PRIMARY KEY REFERENCES credentials(credential_id) ON DELETE CASCADE,
  basis_at BIGINT NOT NULL,
  reminded_at BIGINT NOT NULL
);

UPDATE _schema_version SET version = 45;
