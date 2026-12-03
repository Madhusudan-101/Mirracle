-- ============================================================
-- College RLS admin hardening — run AFTER db/college_onboarding_migration.sql,
-- incremental_migration.sql and incremental_migration_departments.sql.
-- Idempotent (drop policy if exists, then create).
--
-- WHY: the College tenant policies were `public.is_admin() or college_id = current_college_id()`.
-- is_admin() is true for ANY profile with role 'admin', including a delegated admin who holds no
-- grants at all, so such an admin could read — and write into — every college's roster, drives,
-- consents and score verifications straight through PostgREST, bypassing the permission checks in
-- app/services/admin/permissions.py. The Admin Portal reaches these tables only through the backend
-- (service role, which bypasses RLS), so removing the clause costs it nothing.
--
-- A College user keeps exactly their own college; nobody else matches.
-- ============================================================

drop policy if exists colleges_college_read on public.colleges;
create policy colleges_college_read on public.colleges
  for select using (id = public.current_college_id());

drop policy if exists students_college_all on public.students;
create policy students_college_all on public.students
  for all
  using      (college_id = public.current_college_id())
  with check (college_id = public.current_college_id());

drop policy if exists company_drives_college_all on public.company_drives;
create policy company_drives_college_all on public.company_drives
  for all
  using      (college_id = public.current_college_id())
  with check (college_id = public.current_college_id());

drop policy if exists score_verifications_college_all on public.score_verifications;
create policy score_verifications_college_all on public.score_verifications
  for all
  using      (college_id = public.current_college_id())
  with check (college_id = public.current_college_id());

drop policy if exists departments_college_all on public.departments;
create policy departments_college_all on public.departments
  for all
  using      (college_id = public.current_college_id())
  with check (college_id = public.current_college_id());

drop policy if exists college_contacts_own on public.college_contacts;
create policy college_contacts_own on public.college_contacts
  for all
  using      (college_id = public.current_college_id())
  with check (college_id = public.current_college_id());

drop policy if exists college_platform_intent_own on public.college_platform_intent;
create policy college_platform_intent_own on public.college_platform_intent
  for all
  using      (college_id = public.current_college_id())
  with check (college_id = public.current_college_id());

drop policy if exists college_consents_own on public.college_consents;
create policy college_consents_own on public.college_consents
  for all
  using      (college_id = public.current_college_id())
  with check (college_id = public.current_college_id());
