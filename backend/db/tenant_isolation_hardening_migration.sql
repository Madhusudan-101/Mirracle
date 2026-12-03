-- ============================================================
-- Tenant isolation hardening — run AFTER db/college_rls_admin_hardening_migration.sql
-- (and after every migration it names). Idempotent. See docs/security/tenant-isolation-audit.md.
--
-- 1. profiles.college_id is a tenant key, but the guard trigger only froze it for role 'college'.
--    A candidate could PATCH their own profile through PostgREST and move themselves into any college
--    (seeing its restricted jobs and campus drives). Freeze it for every role when the caller is a
--    browser JWT (anon/authenticated). The backend (service_role) is unaffected; it applies its own rule.
-- 2. A student could write their own `applications` / `application_screening_answers` /
--    `ai_interview_sessions` rows directly (status 'hired', another company_id, forged scores). All writes
--    already go through the backend, so those policies become SELECT-only for students.
-- 3. SECURITY DEFINER helpers must not be callable by anon/authenticated browsers.
-- ============================================================

-- 1 ──────────────────────────────────────────────────────────
create or replace function public.guard_profile_privileged_columns()
returns trigger
language plpgsql
set search_path = public
as $$
begin
  if current_user not in ('anon', 'authenticated') then
    return new;
  end if;

  if tg_op = 'INSERT' then
    if new.role is null or new.role not in ('candidate', 'company') then
      raise exception 'Role "%" cannot be self-assigned.', new.role
        using errcode = '42501';
    end if;
    if new.blocked_permanent or new.blocked_until is not null or new.blocked_by is not null then
      raise exception 'An account cannot set its own block state.'
        using errcode = '42501';
    end if;
    if coalesce(new.is_super_admin, false) then
      raise exception 'Super Admin status cannot be self-assigned.'
        using errcode = '42501';
    end if;
    if new.college_id is not null then
      raise exception 'A college link is set by the college''s invite or an Admin, not by the account.'
        using errcode = '42501';
    end if;
  else
    if new.role is distinct from old.role then
      raise exception 'Profile role cannot be changed by the account holder.'
        using errcode = '42501';
    end if;
    -- The tenant link, for EVERY role (it used to be frozen only for 'college').
    if new.college_id is distinct from old.college_id then
      raise exception 'The college link cannot be changed by the account holder.'
        using errcode = '42501';
    end if;
    if new.blocked_permanent is distinct from old.blocked_permanent
       or new.blocked_until  is distinct from old.blocked_until
       or new.blocked_by     is distinct from old.blocked_by
       or new.blocked_reason is distinct from old.blocked_reason
       or new.blocked_at     is distinct from old.blocked_at then
      raise exception 'Block state can only be changed by an Admin.'
        using errcode = '42501';
    end if;
    if new.is_super_admin is distinct from old.is_super_admin then
      raise exception 'Super Admin status can only be changed by a direct database session.'
        using errcode = '42501';
    end if;
  end if;

  return new;
end;
$$;

-- 2 ──────────────────────────────────────────────────────────
-- Guarded with to_regclass() so a project that has not applied one of these feature migrations yet still runs the file.
do $$
begin
  if to_regclass('public.applications') is not null then
    drop policy if exists applications_student_rw on public.applications;
    drop policy if exists applications_student_read on public.applications;
    create policy applications_student_read on public.applications
      for select using (student_id = auth.uid());
  end if;

  if to_regclass('public.application_screening_answers') is not null then
    drop policy if exists asa_student_rw on public.application_screening_answers;
    drop policy if exists asa_student_read on public.application_screening_answers;
    create policy asa_student_read on public.application_screening_answers
      for select using (application_id in (select id from public.applications where student_id = auth.uid()));
  end if;

  if to_regclass('public.ai_interview_sessions') is not null then
    drop policy if exists ai_interview_sessions_student on public.ai_interview_sessions;
    drop policy if exists ai_interview_sessions_student_read on public.ai_interview_sessions;
    create policy ai_interview_sessions_student_read on public.ai_interview_sessions
      for select using (student_id = auth.uid());
  end if;
end $$;

-- 3 ──────────────────────────────────────────────────────────
-- Both overloads exist in different deployments; revoke whichever is present.
do $$
declare r record;
begin
  for r in
    select p.oid::regprocedure as sig
      from pg_proc p join pg_namespace n on n.oid = p.pronamespace
     where n.nspname = 'public'
       and p.proname in ('claim_peer_matchmaking_ticket', 'can_read_ai_interview_turns')
  loop
    execute format('revoke execute on function %s from public, anon, authenticated', r.sig);
    execute format('grant execute on function %s to service_role', r.sig);
  end loop;
end $$;
