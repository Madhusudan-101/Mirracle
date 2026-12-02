-- ============================================================
-- Online Assessment — company-authored coding problems, weighted
-- tests, per-problem limits and question pools
--
-- ADDITIVE ONLY: new nullable / defaulted columns, one new table, one new
-- policy. Nothing is dropped; the 198 platform problems and every existing
-- assessment keep working.
--
--   oa_problems.company_id        NULL = platform library; otherwise the owning company
--   oa_problems.visibility        private | shared ('shared' is reserved: the API
--                                 accepts only 'private' for now)
--   oa_problems.status            draft | validated | rejected (authoring lifecycle).
--                                 A problem is usable only when active AND validated
--                                 AND status = 'validated'.
--   oa_problems.time_limit_ms /   per-problem judge limits; NULL = the judge's
--   oa_problems.memory_mb         defaults (oa_judge.PER_CASE_SECONDS / MEMORY_LIMIT_BYTES)
--   oa_problems.validation_report the server's last validation result (rules, runs)
--   oa_problems.cloned_from       id of the problem this one was copied from
--   oa_problem_tests.weight       share of the score this case carries. Visible
--                                 examples default to 0 (they are shown to the
--                                 candidate, so they should not earn points).
--   oa_problem_solutions          reference solutions (service role only: they are
--                                 the answer key and never leave the server)
--   oa_submissions.passed_weight / total_weight   weighted totals next to the
--                                 unchanged passed / total case counts
--   oa_questions.problem_pool     several problem ids for one slot (NULL = single
--                                 problem in problem_id, unchanged behaviour)
--   oa_attempts.problem_draw      {question_id: problem_id} drawn once at start
--
-- Run AFTER db/online_assessment_precheck_migration.sql (and the other OA files).
-- Re-running is safe. If the platform seed is (re)loaded AFTER this file, run this
-- file again (or use scripts/oa_import/seed_problems.py, which sets status itself).
-- ============================================================

-- ── oa_problems: authoring columns ──────────────────────────────────
alter table public.oa_problems
  add column if not exists company_id        uuid references public.companies(id) on delete cascade,
  add column if not exists visibility        text not null default 'private',
  add column if not exists status            text not null default 'draft',
  add column if not exists time_limit_ms     int,
  add column if not exists memory_mb         int,
  add column if not exists created_by        uuid,
  add column if not exists validation_report jsonb,
  add column if not exists cloned_from       text,
  add column if not exists updated_at        timestamptz not null default now();

alter table public.oa_problems drop constraint if exists oa_problems_visibility_check;
alter table public.oa_problems add constraint oa_problems_visibility_check
  check (visibility in ('private', 'shared'));
alter table public.oa_problems drop constraint if exists oa_problems_status_check;
alter table public.oa_problems add constraint oa_problems_status_check
  check (status in ('draft', 'validated', 'rejected'));
alter table public.oa_problems drop constraint if exists oa_problems_time_limit_check;
alter table public.oa_problems add constraint oa_problems_time_limit_check
  check (time_limit_ms is null or time_limit_ms between 100 and 5000);
alter table public.oa_problems drop constraint if exists oa_problems_memory_check;
alter table public.oa_problems add constraint oa_problems_memory_check
  check (memory_mb is null or memory_mb between 32 and 1024);

create index if not exists idx_oa_problems_company on public.oa_problems(company_id);

-- Backfill: the platform library keeps exactly the problems it had.
update public.oa_problems
   set status = 'validated'
 where company_id is null and validated and status = 'draft';


-- ── oa_problem_tests: weights ───────────────────────────────────────
alter table public.oa_problem_tests
  add column if not exists weight numeric not null default 1;
alter table public.oa_problem_tests drop constraint if exists oa_problem_tests_weight_check;
alter table public.oa_problem_tests add constraint oa_problem_tests_weight_check
  check (weight >= 0 and weight <= 100);

-- Visible examples earn nothing. Only rows still at the default are touched,
-- so re-running never undoes a weight that was set on purpose.
update public.oa_problem_tests set weight = 0 where is_visible and weight = 1;


-- ── Reference solutions (the answer key) ────────────────────────────
create table if not exists public.oa_problem_solutions (
  problem_id text        not null references public.oa_problems(id) on delete cascade,
  language   text        not null check (language in ('python', 'javascript', 'java', 'cpp')),
  source     text        not null,
  updated_at timestamptz not null default now(),
  primary key (problem_id, language)
);


-- ── Weighted totals on submissions ──────────────────────────────────
alter table public.oa_submissions
  add column if not exists passed_weight numeric,
  add column if not exists total_weight  numeric;


-- ── Question pools ──────────────────────────────────────────────────
alter table public.oa_questions
  add column if not exists problem_pool text[];
alter table public.oa_attempts
  add column if not exists problem_draw jsonb;


-- ── RLS (defense in depth; the API uses the service role) ───────────
-- oa_problem_tests and oa_problem_solutions: RLS on, no policies -> service role only.
alter table public.oa_problem_tests     enable row level security;
alter table public.oa_problem_solutions enable row level security;

-- A company user may read the platform library and its own problems — never
-- another company's. Anyone else (candidates included) still reads nothing
-- directly: current_company_id() is NULL for them, so the policy is false.
drop policy if exists oa_problems_company_read on public.oa_problems;
create policy oa_problems_company_read on public.oa_problems
  for select using (
    public.current_company_id() is not null
    and (company_id is null or company_id = public.current_company_id())
  );
