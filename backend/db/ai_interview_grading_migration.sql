-- ============================================================
-- AI Interviews: grading audit fields - Mirracle
-- Run AFTER ai_interview_hiring_migration.sql. Idempotent.
--
-- What it adds to ai_voice_interview_reports:
--   score_evidence   {"overall": quote, "technical": quote, "communication": quote}: the
--                    verbatim transcript quote behind each headline score that was kept.
--                    (Per-question and per-competency quotes live inside per_question and
--                    competency_scores, which are already jsonb.)
--   not_assessed     the scores the grader gave without a quote that could be found in the
--                    transcript, which were therefore dropped (stored as null, "Not Assessed").
--
-- Until this runs, the report webhook stores reports without these fields.
-- ============================================================

alter table public.ai_voice_interview_reports
  add column if not exists score_evidence jsonb,
  add column if not exists not_assessed   text[] not null default '{}';
