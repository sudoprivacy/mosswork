ALTER TABLE expert_assignment_source ADD COLUMN new_user_expert_access_mode TEXT NOT NULL DEFAULT 'legacy'
    CHECK (new_user_expert_access_mode IN ('legacy', 'assigned_only'));
UPDATE _schema_version SET version = 49;
