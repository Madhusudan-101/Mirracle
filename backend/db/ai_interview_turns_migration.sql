-- ============================================================
-- AI Interviews: the real conversation, one row per turn - Mirracle
-- Run AFTER ai_interview_integrity_migration.sql, ai_interview_hiring_migration.sql and
-- ai_interview_grading_migration.sql. Idempotent.
--
-- Until now the "transcript" on a report was the interviewer AI's own short summaries of each
-- answer, so a score was only as honest as that summary. The interviewer agent now records what was
-- actually said (the candidate's final speech-to-text and the interviewer's spoken words), and the
-- report is graded from that.
--
--   ai_voice_interview_turns          one row per turn, written only by the agent's captured events
--                                     through POST /internal/ai-interview-turns (service role). An
--                                     LLM never writes here. Unique (room_id, turn_index), so the
--                                     agent resending a batch updates in place.
--   ai_voice_interview_reports.transcript_source
--                                     'verbatim' = graded from the turns, 'summary' = the interviewer's
--                                     notes were all there was (older flow, or capture failed).
--                                     NULL on reports made before this migration.
--
-- Retention: POST /internal/ai-interview/maintenance deletes turn rows older than
-- AI_INTERVIEW_TRANSCRIPT_RETENTION_DAYS (when set). Scores stay.
-- ============================================================

create table if not exists public.ai_voice_interview_turns (
  id          uuid         primary key default gen_random_uuid(),
  room_id     text         not null
                           references public.ai_voice_interview_sessions(room_id) on delete cascade,
  student_id  uuid         not null references public.profiles(id) on delete cascade,
  turn_index  integer      not null check (turn_index between 0 and 999),
  speaker     text         not null check (speaker in ('candidate','interviewer')),
  text        text         not null check (char_length(text) between 1 and 5000),
  spoken_at   timestamptz  not null,
  created_at  timestamptz  not null default now(),
  unique (room_id, turn_index)
);

create index if not exists idx_ai_voice_interview_turns_room
  on public.ai_voice_interview_turns(room_id, turn_index);
-- The retention job deletes by age.
create index if not exists idx_ai_voice_interview_turns_created
  on public.ai_voice_interview_turns(created_at);

alter table public.ai_voice_interview_reports
  add column if not exists transcript_source text;

alter table public.ai_voice_interview_reports
  drop constraint if exists ai_voice_interview_reports_transcript_source_check;
alter table public.ai_voice_interview_reports
  add constraint ai_voice_interview_reports_transcript_source_check
  check (transcript_source is null or transcript_source in ('verbatim','summary'));

-- Row level security. The API uses the service role; these policies only matter if someone talks to
-- PostgREST directly with a user token. No INSERT / UPDATE / DELETE policy for anyone else.
alter table public.ai_voice_interview_turns enable row level security;

drop policy if exists "service_role_all_ai_voice_interview_turns" on public.ai_voice_interview_turns;
create policy "service_role_all_ai_voice_interview_turns" on public.ai_voice_interview_turns
  for all using (auth.role() = 'service_role') with check (auth.role() = 'service_role');

-- Who may read a room's turns. The check has to look at ai_voice_interview_sessions, which candidates
-- (and companies) deliberately cannot read directly (it holds the company's private rubric), so it runs
-- as the function owner. It only ever answers yes/no for the caller (auth.uid()), and returns nothing else.
--   * a candidate: their own PRACTICE interviews only. A company interview belongs to the hiring team
--     (the candidate does not see its report), so its turns are not readable by the candidate.
--   * a company: only interviews tied to one of its own invitations, on a company the caller owns.
create or replace function public.can_read_ai_interview_turns(p_room_id text, p_student_id uuid)
returns boolean
language sql stable security definer
set search_path = public
as $$
  select exists (
           select 1 from public.ai_voice_interview_sessions s
           where s.room_id = p_room_id and s.invite_id is null
             and p_student_id is not null and p_student_id = auth.uid()
         )
      or exists (
           select 1
           from public.ai_voice_interview_sessions s
           join public.ai_interview_invites i on i.id = s.invite_id
           join public.companies c on c.id = i.company_id
           where s.room_id = p_room_id and c.owner_id = auth.uid()
         );
$$;

drop policy if exists "student_select_own_ai_voice_interview_turns" on public.ai_voice_interview_turns;
drop policy if exists "company_select_own_ai_voice_interview_turns" on public.ai_voice_interview_turns;
drop policy if exists "owner_select_ai_voice_interview_turns" on public.ai_voice_interview_turns;
create policy "owner_select_ai_voice_interview_turns" on public.ai_voice_interview_turns
  for select using (public.can_read_ai_interview_turns(room_id, student_id));
