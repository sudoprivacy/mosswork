ALTER TABLE expert_assignment_source ADD COLUMN IF NOT EXISTS new_user_expert_access_mode TEXT NOT NULL DEFAULT 'legacy';
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint
                   WHERE conrelid='expert_assignment_source'::regclass
                   AND conname='expert_assignment_source_default_mode_check') THEN
        ALTER TABLE expert_assignment_source ADD CONSTRAINT expert_assignment_source_default_mode_check
            CHECK (new_user_expert_access_mode IN ('legacy', 'assigned_only'));
    END IF;
END $$;
UPDATE _schema_version SET version = 49;
