ALTER TABLE expert_assignment_source ADD COLUMN IF NOT EXISTS new_user_expert_access_mode TEXT NOT NULL DEFAULT 'legacy';
ALTER TABLE expert_assignment_source ADD CONSTRAINT expert_assignment_source_default_mode_check
    CHECK (new_user_expert_access_mode IN ('legacy', 'assigned_only'));
UPDATE _schema_version SET version = 49;
