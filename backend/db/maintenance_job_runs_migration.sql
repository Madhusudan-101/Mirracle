-- ============================================================
-- Scheduled jobs: when did a slow job last run? - Mirracle
-- Idempotent. Safe to run before or after any other migration.
--
-- The PeerMeet maintenance endpoint is called every 5 minutes, but some of its work (clearing old
-- report evidence) only needs to happen about once an hour. This one-row-per-job table lets
-- overlapping or repeated calls agree on who runs it: the caller that moves last_run_at forward wins.
-- Written only by the FastAPI service-role client.
--
-- Without this table the backend still works: it falls back to "only in the first 5 minutes of the hour".
-- ============================================================

create table if not exists public.maintenance_job_runs (
  job          text         primary key,
  last_run_at  timestamptz  not null,
  updated_at   timestamptz  not null default now()
);

alter table public.maintenance_job_runs enable row level security;

drop policy if exists service_all_maintenance_job_runs on public.maintenance_job_runs;
create policy service_all_maintenance_job_runs on public.maintenance_job_runs
  for all to service_role using (true) with check (true);
