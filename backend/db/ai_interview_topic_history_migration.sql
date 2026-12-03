-- Personalized practice interviews: store which topic IDs were used in each
-- interview so the next session can avoid repeating them.
--
-- Additive only: a new nullable column on the existing reports table.
-- Run once, idempotent (the IF NOT EXISTS guard).

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_name = 'ai_voice_interview_reports'
          AND column_name = 'topic_ids'
    ) THEN
        ALTER TABLE ai_voice_interview_reports
            ADD COLUMN topic_ids jsonb DEFAULT NULL;

        COMMENT ON COLUMN ai_voice_interview_reports.topic_ids IS
            'Array of topic bank IDs used in this practice interview, for variety across sessions.';
    END IF;
END $$;
