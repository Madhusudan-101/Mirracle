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
--   grader_runs      how many times the structured grading ran (default 3); the stored scores
--                    are the median of the runs that succeeded.
--   grader_spread    max minus min of the runs' overall scores (0-100). Null with one run.
--   low_grader_agreement  true when grader_spread is above 15 points: the runs disagreed, so the
--                    hiring team should read the transcript before leaning on the number.
--
-- Until this runs, the report webhook stores reports without these fields.
-- ============================================================

alter table public.ai_voice_interview_reports
  add column if not exists score_evidence jsonb,
  add column if not exists not_assessed   text[] not null default '{}',
  add column if not exists grader_runs    integer,
  add column if not exists grader_spread  numeric
    check (grader_spread is null or grader_spread between 0 and 100),
  add column if not exists low_grader_agreement boolean not null default false;
