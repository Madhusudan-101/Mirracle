-- ============================================================
-- Job scoring: weight coverage + a visible "scoring failed" state.
--
--   application_analyses.weight_coverage_pct
--       Sum of the recruiter's ORIGINAL weights for the dimensions that had
--       real data when the application was scored (0-100). 60 means the
--       composite was computed on 60% of the job's weighting.
--   application_analyses.unavailable_dimensions
--       The dimensions decided (in code, from the data) to have no data, e.g.
--       {interview,assessment}. Their scores are forced to null and their
--       weight is excluded from the composite.
--   applications.status = 'scoring_failed'
--       The model output failed validation twice (or the run errored), so
--       the application is no longer left at 'scoring' or silently reset.
--
-- Run AFTER db/jobs_and_applications_migration.sql. Idempotent.
-- ============================================================

alter table public.application_analyses
  add column if not exists weight_coverage_pct    numeric
    check (weight_coverage_pct is null or weight_coverage_pct between 0 and 100),
  add column if not exists unavailable_dimensions text[] not null default '{}';

alter table public.applications
  drop constraint if exists applications_status_check;
alter table public.applications
  add constraint applications_status_check check (status in (
    'applied', 'scoring', 'scored', 'scoring_failed', 'shortlisted', 'in_interview', 'hired', 'rejected'
  ));
