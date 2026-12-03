# Tenant isolation audit

**Rule under audit:** no user may read or write another college's data (and, by the same rule, another company's).

- Branch: `claude/tenant-isolation-audit`
- Scope: every route under `backend/app/routers/*`, every RLS policy and SECURITY DEFINER function in `backend/` (including the root `incremental_migration*.sql`), storage policies, and the frontend's direct Supabase usage.
- Method: reading the code, then running each suspicious case (a) through the real FastAPI app on in-memory fakes and (b) as the real `anon` / `authenticated` Postgres roles on a scratch database built from the repo's migration chain.
- Companion tests: `backend/tests/integration/test_tenant_isolation_api.py` (181 tests) and `backend/tests/integration/test_tenant_isolation_sql.py` (98 tests, needs a scratch Postgres).

## 1. Findings

| # | Severity | Finding | Where | Status |
|---|---|---|---|---|
| F-01 | **Critical** | `PATCH /auth/profile` turned the free-text `collegeName` into `profiles.college_id` for **any role**. A TPO of College A sending `{"collegeName":"Beta College"}` became a TPO of B and could list, edit and delete B's students, drives and departments; a candidate could switch college the same way and see its restricted jobs and campus drives. | `backend/app/routers/shared/auth.py` `update_profile_route` (was ~L684–690) | **Fixed** (code) |
| F-02 | **High** | Eight college tenant policies were `public.is_admin() or college_id = current_college_id()`. `is_admin()` is true for *any* profile with role `admin`, including a delegated admin with **no grants**, so such an admin could read and write every college's roster, drives, departments, consents, contacts, platform intent and score verifications straight through PostgREST, bypassing `services/admin/permissions.py`. The existing SQL test already expected a hardening file that did not exist. | Policies `colleges_college_read`, `students_college_all`, `company_drives_college_all`, `score_verifications_college_all`, `departments_college_all`, `college_contacts_own`, `college_platform_intent_own`, `college_consents_own` | **Fixed** (migration 1) |
| F-03 | **High** | `guard_profile_privileged_columns` froze `college_id` only when `new.role = 'college'`. A candidate could `update profiles set college_id = …` on their own row through PostgREST: same effect as F-01. | `backend/db/admin_permissions_migration.sql` §4 (trigger body) | **Fixed** (migration 2) |
| F-04 | **High** | Students had write access to their own application data from the browser: `applications_student_rw`, `asa_student_rw` and `ai_interview_sessions_student` were `FOR ALL`. A student could insert an application to a job they cannot see, set their own status to `hired`, point it at another company, or forge interview-session rows. The backend always uses the service client, so no product flow needs this. | `db/jobs_and_applications_migration.sql`, `db/screening_questions_migration.sql`, `db/job_drives_migration.sql` | **Fixed** (migration 2: select-only) |
| F-05 | **High** | `claim_peer_matchmaking_ticket` (SECURITY DEFINER) was granted to `service_role` but never revoked from `public`, so `anon` and `authenticated` could call it for any student id (hijack a waiting student's ticket, learn their id). | `db/peer_*_migration.sql` | **Fixed** (migration 2) |
| F-06 | **Medium** | `_ensure_profile` trusted `collegeId` from the user-editable auth metadata when creating a profile, so a forged sign-up could belong to any college. | `shared/auth.py` `_ensure_profile`, `GET /auth/profile` | **Fixed** (code) |
| F-07 | **Medium** | A company may create (or clone) a drive for **any** `college_id`, and it then appears in that college's platform view. There is no "invited by this college" concept in the schema. | `company/drives.py` `create_drive_route`, `clone` | **Not fixed** — product decision (see §6) |
| F-08 | Low | `set_round_status_route` did not check that the application's student belongs to the drive's college, so a company could record a round decision for another college's student against this college's drive. | `company/drives.py` `set_round_status_route` | **Fixed** (code) |
| F-09 | Low | The `oa_invites` updates after sending an invite / reading a result were keyed by `application_id` only, not by assessment. | `company/assessment.py` `invite`, `result_detail` | **Fixed** (code) |
| F-10 | Low | `can_read_ai_interview_turns` (SECURITY DEFINER) was executable by `anon`. | `db/ai_interview_turns_migration.sql` | **Fixed** (migration 2) |
| F-11 | Low | A TPO can edit score columns (e.g. `employability_score`) on their own roster directly through RLS. Integrity issue, not a tenancy one. | `students_college_all` | **Not fixed** — recommendation below |
| F-12 | Info | `jobs` and `job_visible_colleges` policies reference each other, so a direct PostgREST read of either fails with `42P17`. It fails **closed**, and the frontend uses Supabase only for Google OAuth. | `db/jobs_and_applications_migration.sql` | **Not fixed** |
| F-13 | Info | PeerMeet routes (`/candidate/peer-*`, 24 of them) depend on `get_current_user`, not `require_candidate_role`, so a TPO or company account can call them. Every row they touch is keyed by the caller's own id, so this is **not** a cross-tenant read, but a non-student can enter the matchmaking pool and be paired with a student. Found while writing the role-boundary tests. | `candidate/peer.py`, `candidate/peer_safety.py` | **Not fixed** — recommendation below |
| A-01 | Accepted | Any signed-in user can read a company's public profile row (`authenticated_read_companies`): name, industry, size, website, logo, verified flag, owner id. By design (candidates browse companies); no contact details live on it. Asserted in the SQL tests; `anon` cannot read it. | `db/company_migration.sql` | By design |

### Checked and found safe

- All college routes: `college_id` comes from `get_current_tpo` (the caller's profile row), the data is read through the caller's own JWT (RLS) **and** an explicit tenant filter. An id from another college in the URL, query or body returns 404 or is filtered out. A client-supplied `college_id` / `collegeId` is ignored. CSV upload cannot override it.
- All company job / applicant / assessment / AI-interview / OA-problem / role routes check ownership against the caller's company; a foreign object returns 404.
- Every `/admin/*` route has a permission dependency; scoped grants are enforced; the five any-admin routes are listed in §2 with the reason each is safe.
- Every `/internal/*` service route verifies a bearer secret and an HMAC-signed, time-limited body in constant time.
- The `admin_*` RPCs are `service_role`-only.
- Storage: the only bucket with browser policies is `company-logos` (public read, write only under the caller's own `<company_id>/` folder). `tailored-resumes` is private with no browser policy.
- Frontend: no `supabase.from(...)` or `.rpc(...)` calls; Supabase is used for Google OAuth only. A direct PostgREST path therefore only matters to someone calling it by hand with their own JWT, which is exactly what §3 tests.

## 2. Route inventory

238 routes (static scan of the handler and what it calls, one to four calls deep, so a table list can over-approximate; "R" = reads, "W" = writes). Every `/admin/*` route additionally reads `admin_user_permissions` and may write an `admin_events` row (the permission check and the audit log); the aggregate data itself comes from `admin_*` RPCs that are `service_role`-only.

Any-admin routes (no grant needed), with why each is safe:
`GET /admin/me` and `GET /admin/permissions/catalog` (the caller's own grants / static list), `GET /admin/admin-users/{id}/permissions` (self or Super Admin only, checked in the handler), `GET /admin/overview` and `GET /admin/search` (aggregate counts; search returns nothing without a grant — asserted in the API tests).

### Admin portal (`/admin/*`)

| Method | Path | Who can call | Tables (R = read, W = write) | Scoping | Verdict |
|---|---|---|---|---|---|
| GET | `/admin/live-activity` | Admin holding `audit.view` | R: admin_user_permissions; W: admin_events | admin permission | SAFE |
| GET | `/admin/audit-log` | Admin holding `audit.view` | R: admin_user_permissions; W: admin_events | admin permission | SAFE |
| GET | `/admin/audit-log/export` | Admin holding `audit.export` | R: admin_user_permissions; W: admin_events | admin permission | SAFE |
| GET | `/admin/me` | Any admin (see note) | R: admin_user_permissions | role `admin` on profile row | SAFE — caller's own grants |
| GET | `/admin/permissions/catalog` | Any admin (see note) | none | role `admin` on profile row | SAFE — static list of permission names |
| POST | `/admin/admin-users` | Super Admin only | W: admin_events, profiles | is_super_admin on profile row | SAFE |
| GET | `/admin/admin-users/{user_id}/permissions` | Any admin (see note) | R: admin_user_permissions | role `admin` on profile row | SAFE — self or Super Admin only (checked in handler) |
| POST | `/admin/admin-users/{user_id}/permissions` | Super Admin only | R: profiles; W: admin_events, admin_user_permissions | is_super_admin on profile row | SAFE |
| POST | `/admin/admin-users/{user_id}/permissions/{permission_id}/revoke revoke` | Public / own credentials | none | n/a (credentials in body / public) | SAFE |
| POST | `/admin/admin-users/{user_id}/permissions/revoke-all` | Super Admin only | R: profiles; W: admin_events, admin_user_permissions | is_super_admin on profile row | SAFE |
| GET | `/admin/alerts` | Admin holding `alerts.view` | R: admin_user_permissions; W: admin_events | admin permission | SAFE |
| GET | `/admin/candidates` | Admin holding `candidates.view` | R: admin_user_permissions; W: admin_events | admin permission | SAFE |
| GET | `/admin/candidates/export` | Admin holding `candidates.export` | R: admin_user_permissions; W: admin_events | admin permission | SAFE |
| GET | `/admin/options` | Admin holding `candidates.view` | R: admin_user_permissions, colleges, companies; W: admin_events | admin permission | SAFE |
| GET | `/admin/colleges` | Admin holding `colleges.view` | R: admin_user_permissions; W: admin_events | admin permission | SAFE |
| GET | `/admin/colleges/export` | Admin holding `colleges.export` | R: admin_user_permissions; W: admin_events | admin permission | SAFE |
| GET | `/admin/colleges/{college_id}` | Admin holding `colleges.view` (scoped by path id) | R: admin_user_permissions, colleges, profiles; W: admin_events | admin permission; college/company scope enforced | SAFE |
| POST | `/admin/colleges/{college_id}/suspend` | Admin holding `colleges.suspend` (scoped by path id) | R: admin_user_permissions, colleges; W: admin_events, profiles | admin permission; college/company scope enforced | SAFE |
| POST | `/admin/colleges/{college_id}/reactivate` | Admin holding `colleges.suspend` (scoped by path id) | R: admin_user_permissions, colleges; W: admin_events, profiles | admin permission; college/company scope enforced | SAFE |
| POST | `/admin/colleges` | Admin holding `colleges.create` | R: admin_user_permissions; W: admin_events, colleges, profiles | admin permission | SAFE |
| GET | `/admin/companies` | Admin holding `companies.view` | R: admin_user_permissions; W: admin_events | admin permission | SAFE |
| GET | `/admin/companies/export` | Admin holding `companies.export` | R: admin_user_permissions; W: admin_events | admin permission | SAFE |
| GET | `/admin/companies/{company_id}` | Admin holding `companies.view` (scoped by path id) | R: admin_user_permissions; W: admin_events | admin permission; college/company scope enforced | SAFE |
| GET | `/admin/departments` | Admin holding `analytics.view` | R: admin_user_permissions; W: admin_events | admin permission | SAFE |
| GET | `/admin/finance/summary` | Admin holding `billing.view` | R: admin_user_permissions; W: admin_events | admin permission | SAFE |
| GET | `/admin/overview` | Any admin (see note) | none | role `admin` on profile row | SAFE — any admin by design (aggregate counts only; asserted in tests) |
| GET | `/admin/trends` | Admin holding `analytics.view` | R: admin_user_permissions; W: admin_events | admin permission | SAFE |
| GET | `/admin/activity` | Admin holding `analytics.view` | R: admin_user_permissions; W: admin_events | admin permission | SAFE |
| GET | `/admin/placements` | Admin holding `analytics.view` | R: admin_user_permissions; W: admin_events | admin permission | SAFE |
| GET | `/admin/peer-safety/reports` | Admin holding `peer_safety.view` | R: admin_user_permissions, peer_user_reports, profiles; W: admin_events | admin permission | SAFE |
| GET | `/admin/peer-safety/reports/{report_id}` | Admin holding `peer_safety.view` | R: admin_user_permissions, peer_sanctions, peer_user_reports, profiles; W: admin_events | admin permission | SAFE |
| POST | `/admin/peer-safety/reports/{report_id}/resolve` | Admin holding `peer_safety.resolve` | R: admin_user_permissions; W: admin_events, peer_sanctions, peer_user_reports | admin permission | SAFE |
| GET | `/admin/drives` | Admin holding `drives.view` | R: admin_user_permissions; W: admin_events | admin permission | SAFE |
| GET | `/admin/drives/export` | Admin holding `drives.export` | R: admin_user_permissions; W: admin_events | admin permission | SAFE |
| GET | `/admin/partnerships` | Admin holding `partnerships.view` | R: admin_user_permissions; W: admin_events | admin permission | SAFE |
| GET | `/admin/partnerships/export` | Admin holding `partnerships.export` | R: admin_user_permissions; W: admin_events | admin permission | SAFE |
| GET | `/admin/ctc-by-company` | Admin holding `analytics.view` | R: admin_user_permissions; W: admin_events | admin permission | SAFE |
| GET | `/admin/reports/application-funnel/export` | Admin holding `reports.export` | R: admin_user_permissions; W: admin_events | admin permission | SAFE |
| GET | `/admin/reports/compensation/export` | Admin holding `reports.export` | R: admin_user_permissions; W: admin_events | admin permission | SAFE |
| GET | `/admin/reports/platform-usage` | Admin holding `reports.view` | R: admin_user_permissions; W: admin_events | admin permission | SAFE |
| GET | `/admin/search` | Any admin (see note) | R: admin_user_permissions | role `admin` on profile row | SAFE — any admin by design; returns nothing without a grant (asserted in tests) |
| GET | `/admin/system-health` | Admin holding `system.view` | R: admin_user_permissions, profiles; W: admin_events | admin permission | SAFE |
| GET | `/admin/users` | Admin holding `users.view` | R: admin_user_permissions; W: admin_events | admin permission | SAFE |
| GET | `/admin/users/export` | Admin holding `users.export` | R: admin_user_permissions; W: admin_events | admin permission | SAFE |
| GET | `/admin/users/{user_id}` | Admin holding `users.view` | R: admin_user_permissions, applications; W: admin_events | admin permission | SAFE |
| POST | `/admin/users/{user_id}/block` | Admin holding `users.block` | R: admin_user_permissions; W: admin_events, profiles | admin permission | SAFE |
| POST | `/admin/users/{user_id}/unblock` | Admin holding `users.unblock` | R: admin_user_permissions; W: admin_events, profiles | admin permission | SAFE |

### Candidate (`/candidate/*`)

| Method | Path | Who can call | Tables (R = read, W = write) | Scoping | Verdict |
|---|---|---|---|---|---|
| GET | `/candidate/ai-interview/assignments` | Candidate | R: ai_interview_templates, companies; W: ai_interview_invites | caller's own user id (+ own college for drive visibility) | SAFE |
| GET | `/candidate/ai-interview/config` | Candidate | R: ai_voice_interview_sessions | caller's own user id (+ own college for drive visibility) | SAFE |
| POST | `/candidate/ai-interview/session` | Candidate | R: ai_interview_templates, ai_voice_interview_reports, companies, resume_analyses; W: ai_interview_invites, ai_voice_interview_sessions | caller's own user id (+ own college for drive visibility) | SAFE |
| POST | `/candidate/ai-interview/session/{room_id}/abort` | Candidate | R: ai_voice_interview_reports; W: ai_interview_invites, ai_voice_interview_sessions | caller's own user id (+ own college for drive visibility) | SAFE |
| POST | `/candidate/ai-interview/session/{room_id}/rejoin` | Candidate | R: ai_interview_templates, ai_voice_interview_reports, ai_voice_interview_sessions | caller's own user id (+ own college for drive visibility) | SAFE |
| POST | `/candidate/ai-interview/assignments/{invite_id}/accommodation` | Candidate | R: ai_interview_templates, companies, profiles; W: ai_interview_invites | caller's own user id (+ own college for drive visibility) | SAFE |
| POST | `/candidate/ai-interview/session/{room_id}/integrity-events` | Candidate | R: ai_voice_interview_sessions; W: ai_voice_interview_integrity_events | caller's own user id (+ own college for drive visibility) | SAFE |
| GET | `/candidate/ai-interview/reports` | Candidate | R: ai_voice_interview_integrity_events, ai_voice_interview_reports | caller's own user id (+ own college for drive visibility) | SAFE |
| GET | `/candidate/ai-interview/reports/{room_id}` | Candidate | R: ai_voice_interview_integrity_events, ai_voice_interview_reports | caller's own user id (+ own college for drive visibility) | SAFE |
| GET | `/candidate/ai-interview/reports/{room_id}/turns` | Candidate | R: ai_voice_interview_reports, ai_voice_interview_turns | caller's own user id (+ own college for drive visibility) | SAFE |
| POST | `/api/v1/analyze/{username}` | Any signed-in user (own data) | R: rpc:consume_llm_quota | caller's own user id | SAFE |
| GET | `/api/v1/analyze-resume/me` | Any signed-in user (own data) | R: resume_analyses | caller's own user id | SAFE |
| POST | `/api/v1/analyze-resume` | Any signed-in user (own data) | R: rpc:consume_llm_quota; W: model_versions, resume_analyses | caller's own user id | SAFE |
| POST | `/api/v1/analyze-linkedin` | Any signed-in user (own data) | R: resume_analyses, rpc:consume_llm_quota; W: linkedin_analyses, model_versions | caller's own user id | SAFE |
| GET | `/candidate/oa` | Candidate | R: applications, companies, job_drives, jobs, oa_assessments, oa_attempts, oa_invites | caller's own user id (+ own college for drive visibility) | SAFE |
| GET | `/candidate/oa/{application_id}` | Candidate | R: applications, companies, job_drives, jobs, oa_answers, oa_invites, oa_problems, oa_submissions, profiles; W: oa_assessments, oa_attempts, oa_questions, oa_sections | caller's own user id (+ own college for drive visibility) | SAFE |
| POST | `/candidate/oa/{application_id}/start` | Candidate | R: applications, job_drives, jobs, oa_answers, oa_invites, oa_problem_tests, oa_problems, oa_submissions; W: oa_assessments, oa_attempts, oa_questions, oa_sections | caller's own user id (+ own college for drive visibility) | SAFE |
| GET | `/candidate/oa/{application_id}/session` | Candidate | R: applications, job_drives, jobs, oa_answers, oa_problem_tests, oa_problems, oa_submissions; W: oa_assessments, oa_attempts, oa_questions, oa_sections | caller's own user id (+ own college for drive visibility) | SAFE |
| PUT | `/candidate/oa/{application_id}/answers` | Candidate | R: applications, job_drives, jobs, oa_problems, oa_submissions; W: oa_answers, oa_assessments, oa_attempts, oa_questions, oa_sections | caller's own user id (+ own college for drive visibility) | SAFE |
| POST | `/candidate/oa/{application_id}/sections/submit` | Candidate | R: job_drives, job_skills, job_weights, jobs, oa_answers, oa_problem_tests, oa_problems, oa_submissions, resume_analyses; W: application_analyses, applications, model_versions, oa_assessments, oa_attempts, oa_questions, oa_sections | caller's own user id (+ own college for drive visibility) | SAFE |
| POST | `/candidate/oa/{application_id}/events` | Candidate | R: applications, job_drives, jobs, oa_problems; W: oa_assessments, oa_attempts, oa_events, oa_questions, oa_sections | caller's own user id (+ own college for drive visibility) | SAFE |
| POST | `/candidate/oa/{application_id}/snapshots` | Candidate | R: applications, job_drives, jobs, oa_problems; W: oa_assessments, oa_attempts, oa_questions, oa_sections, oa_snapshots | caller's own user id (+ own college for drive visibility) | SAFE |
| GET | `/candidate/oa/{application_id}/feedback` | Candidate | R: applications, job_drives, jobs, oa_answers, oa_feedback, oa_problems, oa_submissions; W: oa_assessments, oa_attempts, oa_questions, oa_sections | caller's own user id (+ own college for drive visibility) | SAFE |
| POST | `/candidate/oa/{application_id}/feedback` | Candidate | R: applications, job_drives, jobs, oa_answers, oa_problems, oa_submissions; W: oa_assessments, oa_attempts, oa_feedback, oa_questions, oa_sections | caller's own user id (+ own college for drive visibility) | SAFE |
| POST | `/candidate/oa/{application_id}/questions/{question_id}/run` | Candidate | R: applications, job_drives, jobs, oa_answers, oa_problem_tests, oa_problems, oa_submissions; W: oa_assessments, oa_attempts, oa_questions, oa_sections | caller's own user id (+ own college for drive visibility) | SAFE |
| POST | `/candidate/oa/{application_id}/questions/{question_id}/submit` | Candidate | R: applications, job_drives, jobs, oa_problem_tests, oa_problems; W: oa_answers, oa_assessments, oa_attempts, oa_questions, oa_sections, oa_submissions | caller's own user id (+ own college for drive visibility) | SAFE |
| GET | `/candidate/jobs` | Candidate | R: applications, companies, job_drives, job_screening_questions, jobs, profiles | caller's own user id (+ own college for drive visibility) | SAFE |
| GET | `/candidate/jobs/options/colleges` | Candidate | R: colleges | caller's own user id (+ own college for drive visibility) | SAFE |
| GET | `/candidate/jobs/applications` | Candidate | R: application_analyses, application_round_results, applications, companies, job_drive_rounds, job_drives, jobs | caller's own user id (+ own college for drive visibility) | SAFE |
| GET | `/candidate/jobs/applications/{application_id}` | Candidate | R: application_analyses, application_screening_answers, applications, job_screening_questions | caller's own user id (+ own college for drive visibility) | SAFE |
| GET | `/candidate/jobs/applications/{application_id}/rounds` | Candidate | R: application_round_results, applications, job_drive_rounds, job_drives | caller's own user id (+ own college for drive visibility) | SAFE |
| GET | `/candidate/jobs/applications/{application_id}/prep-plan` | Candidate | R: application_analyses, applications, job_drive_rounds, job_drives, job_skills, job_weights, jobs, rpc:consume_llm_quota; W: application_prep_plans | caller's own user id (+ own college for drive visibility) | SAFE |
| GET | `/candidate/jobs/{job_id}` | Candidate | R: applications, companies, job_drive_rounds, job_drives, job_screening_questions, job_skills, jobs, profiles | caller's own user id (+ own college for drive visibility) | SAFE |
| POST | `/candidate/jobs/{job_id}/application-drafts` | Candidate | R: job_drives, job_screening_questions, job_skills, jobs, profiles, resume_analyses, rpc:consume_llm_quota | caller's own user id (+ own college for drive visibility) | SAFE |
| POST | `/candidate/jobs/{job_id}/apply` | Candidate | R: job_drives, job_screening_questions, jobs, profiles, resume_analyses; W: application_screening_answers, applications | caller's own user id (+ own college for drive visibility) | SAFE |
| POST | `/candidate/peer-session-token` | Any signed-in user (own data) | R: colleges, peer_consents, peer_matchmaking_tickets, peer_sanctions, peer_scheduled_meetings, profiles | caller's own user id | NEEDS REVIEW (F-13) — any signed-in role may call; rows keyed by caller's own id |
| POST | `/candidate/peer-matchmaking/request` | Any signed-in user (own data) | R: colleges, peer_consents, peer_sanctions, profiles, rpc:claim_peer_matchmaking_ticket; W: peer_matchmaking_tickets | caller's own user id | NEEDS REVIEW (F-13) — any signed-in role may call; rows keyed by caller's own id |
| POST | `/candidate/peer-matchmaking/cancel` | Any signed-in user (own data) | W: peer_matchmaking_tickets | caller's own user id | NEEDS REVIEW (F-13) — any signed-in role may call; rows keyed by caller's own id |
| POST | `/candidate/peer-matchmaking/end` | Any signed-in user (own data) | W: peer_matchmaking_tickets | caller's own user id | NEEDS REVIEW (F-13) — any signed-in role may call; rows keyed by caller's own id |
| GET | `/candidate/peer-meetings` | Any signed-in user (own data) | R: peer_scheduled_meetings | caller's own user id | NEEDS REVIEW (F-13) — any signed-in role may call; rows keyed by caller's own id |
| GET | `/candidate/peer-meetings/upcoming` | Any signed-in user (own data) | R: peer_blocks, peer_scheduled_meetings, profiles | caller's own user id | NEEDS REVIEW (F-13) — any signed-in role may call; rows keyed by caller's own id |
| POST | `/candidate/peer-meetings` | Any signed-in user (own data) | R: peer_blocks, peer_consents, peer_preferences, peer_sanctions, profiles; W: ai_interview_invites, peer_scheduled_meetings | caller's own user id | NEEDS REVIEW (F-13) — any signed-in role may call; rows keyed by caller's own id |
| PATCH | `/candidate/peer-meetings/{meeting_id}` | Any signed-in user (own data) | R: peer_consents, peer_preferences, peer_sanctions, profiles; W: ai_interview_invites, peer_scheduled_meetings | caller's own user id | NEEDS REVIEW (F-13) — any signed-in role may call; rows keyed by caller's own id |
| DELETE | `/candidate/peer-meetings/{meeting_id}` | Any signed-in user (own data) | R: peer_preferences, profiles; W: ai_interview_invites, peer_scheduled_meetings | caller's own user id | NEEDS REVIEW (F-13) — any signed-in role may call; rows keyed by caller's own id |
| POST | `/candidate/peer-meetings/{meeting_id}/join` | Any signed-in user (own data) | R: colleges, peer_blocks, peer_consents, peer_sanctions, profiles; W: peer_scheduled_meetings | caller's own user id | NEEDS REVIEW (F-13) — any signed-in role may call; rows keyed by caller's own id |
| GET | `/candidate/peer-reports` | Any signed-in user (own data) | R: peer_interview_reports, profiles | caller's own user id | NEEDS REVIEW (F-13) — any signed-in role may call; rows keyed by caller's own id |
| GET | `/candidate/peer-history` | Any signed-in user (own data) | R: peer_blocks, peer_feedback, peer_interview_reports, peer_matchmaking_tickets, peer_scheduled_meetings, profiles | caller's own user id | NEEDS REVIEW (F-13) — any signed-in role may call; rows keyed by caller's own id |
| GET | `/candidate/peer-preferences` | Any signed-in user (own data) | R: peer_preferences | caller's own user id | NEEDS REVIEW (F-13) — any signed-in role may call; rows keyed by caller's own id |
| PUT | `/candidate/peer-preferences` | Any signed-in user (own data) | W: peer_preferences | caller's own user id | NEEDS REVIEW (F-13) — any signed-in role may call; rows keyed by caller's own id |
| POST | `/candidate/peer-safety/reports` | Any signed-in user (own data) | R: peer_matchmaking_tickets, peer_scheduled_meetings, profiles; W: peer_blocks, peer_sanctions, peer_user_reports | caller's own user id | NEEDS REVIEW (F-13) — any signed-in role may call; rows keyed by caller's own id |
| GET | `/candidate/peer-safety/reports` | Any signed-in user (own data) | R: peer_user_reports | caller's own user id | NEEDS REVIEW (F-13) — any signed-in role may call; rows keyed by caller's own id |
| GET | `/candidate/peer-safety/blocks` | Any signed-in user (own data) | R: peer_blocks | caller's own user id | NEEDS REVIEW (F-13) — any signed-in role may call; rows keyed by caller's own id |
| POST | `/candidate/peer-safety/blocks` | Any signed-in user (own data) | R: peer_matchmaking_tickets, peer_scheduled_meetings, profiles; W: peer_blocks | caller's own user id | NEEDS REVIEW (F-13) — any signed-in role may call; rows keyed by caller's own id |
| DELETE | `/candidate/peer-safety/blocks/{block_id}` | Any signed-in user (own data) | W: peer_blocks | caller's own user id | NEEDS REVIEW (F-13) — any signed-in role may call; rows keyed by caller's own id |
| GET | `/candidate/peer-safety/guidelines` | Any signed-in user (own data) | R: peer_consents | caller's own user id | NEEDS REVIEW (F-13) — any signed-in role may call; rows keyed by caller's own id |
| POST | `/candidate/peer-safety/guidelines/accept` | Any signed-in user (own data) | none | caller's own user id | NEEDS REVIEW (F-13) — any signed-in role may call; rows keyed by caller's own id |
| POST | `/candidate/peer-safety/feedback` | Any signed-in user (own data) | none | caller's own user id | NEEDS REVIEW (F-13) — any signed-in role may call; rows keyed by caller's own id |
| GET | `/candidate/peer-safety/feedback` | Any signed-in user (own data) | R: peer_feedback | caller's own user id | NEEDS REVIEW (F-13) — any signed-in role may call; rows keyed by caller's own id |
| GET | `/candidate/peer-safety/status` | Any signed-in user (own data) | R: peer_sanctions | caller's own user id | NEEDS REVIEW (F-13) — any signed-in role may call; rows keyed by caller's own id |
| POST | `/api/practice/{username}/recommendations` | Public / own credentials | none | n/a (credentials in body / public) | SAFE |
| POST | `/candidate/applications/{application_id}/tailor-resume` | Candidate | R: application_analyses, applications, job_skills, jobs, resume_analyses, rpc:consume_llm_quota; W: resume_tailoring_hunks, resume_tailoring_runs | caller's own user id (+ own college for drive visibility) | SAFE |
| GET | `/candidate/resume-tailoring/{run_id}` | Candidate | R: resume_tailoring_hunks, resume_tailoring_runs | caller's own user id (+ own college for drive visibility) | SAFE |
| PATCH | `/candidate/resume-tailoring/{run_id}` | Candidate | W: resume_tailoring_hunks, resume_tailoring_runs | caller's own user id (+ own college for drive visibility) | SAFE |
| POST | `/candidate/resume-tailoring/{run_id}/render-pdf` | Candidate | R: resume_tailoring_hunks; W: resume_tailoring_runs | caller's own user id (+ own college for drive visibility) | SAFE |

### College / TPO portal (`/api/students`, `/api/drives`, `/api/departments`, `/api/shortlist`, `/api/dashboard`)

| Method | Path | Who can call | Tables (R = read, W = write) | Scoping | Verdict |
|---|---|---|---|---|---|
| GET | `/api/dashboard/stats` | TPO (role `college`, linked to a college) | R: company_drives, students | `college_id` from caller's profile row; user-JWT client (RLS) + explicit filter | SAFE |
| GET | `/api/dashboard/score-distribution` | TPO (role `college`, linked to a college) | R: students | `college_id` from caller's profile row; user-JWT client (RLS) + explicit filter | SAFE |
| GET | `/api/departments/` | TPO (role `college`, linked to a college) | R: departments, students | `college_id` from caller's profile row; user-JWT client (RLS) + explicit filter | SAFE |
| POST | `/api/departments/` | TPO (role `college`, linked to a college) | W: admin_events, departments | `college_id` from caller's profile row; user-JWT client (RLS) + explicit filter | SAFE |
| GET | `/api/departments/{department_id}` | TPO (role `college`, linked to a college) | R: departments, students | `college_id` from caller's profile row; user-JWT client (RLS) + explicit filter | SAFE |
| PUT | `/api/departments/{department_id}` | TPO (role `college`, linked to a college) | R: students; W: admin_events, departments | `college_id` from caller's profile row; user-JWT client (RLS) + explicit filter | SAFE |
| DELETE | `/api/departments/{department_id}` | TPO (role `college`, linked to a college) | W: admin_events, departments | `college_id` from caller's profile row; user-JWT client (RLS) + explicit filter | SAFE |
| GET | `/api/drives/` | TPO (role `college`, linked to a college) | R: company_drives | `college_id` from caller's profile row; user-JWT client (RLS) + explicit filter | SAFE |
| POST | `/api/drives/` | TPO (role `college`, linked to a college) | W: admin_events, company_drives | `college_id` from caller's profile row; user-JWT client (RLS) + explicit filter | SAFE |
| PUT | `/api/drives/{drive_id}` | TPO (role `college`, linked to a college) | W: admin_events, company_drives | `college_id` from caller's profile row; user-JWT client (RLS) + explicit filter | SAFE |
| DELETE | `/api/drives/{drive_id}` | TPO (role `college`, linked to a college) | W: admin_events, company_drives | `college_id` from caller's profile row; user-JWT client (RLS) + explicit filter | SAFE |
| GET | `/api/drives/{drive_id}/eligible` | TPO (role `college`, linked to a college) | R: company_drives, students | `college_id` from caller's profile row; user-JWT client (RLS) + explicit filter | SAFE |
| GET | `/api/dashboard/onboarding` | TPO (role `college`, linked to a college) | R: college_consents, college_contacts, college_platform_intent, colleges, departments | `college_id` from caller's profile row; user-JWT client (RLS) + explicit filter | SAFE |
| PUT | `/api/dashboard/onboarding` | TPO (role `college`, linked to a college) | R: profiles; W: admin_events, college_consents, college_contacts, college_platform_intent, colleges, departments | `college_id` from caller's profile row; user-JWT client (RLS) + explicit filter | SAFE |
| GET | `/api/dashboard/platform` | TPO (role `college`, linked to a college) | R: applications, job_drives, students | `college_id` from caller's profile row; user-JWT client (RLS) + explicit filter | SAFE |
| POST | `/api/shortlist/filter` | TPO (role `college`, linked to a college) | R: students | `college_id` from caller's profile row; user-JWT client (RLS) + explicit filter | SAFE |
| GET | `/api/shortlist/export` | TPO (role `college`, linked to a college) | R: students | `college_id` from caller's profile row; user-JWT client (RLS) + explicit filter | SAFE |
| GET | `/api/students/` | TPO (role `college`, linked to a college) | R: students | `college_id` from caller's profile row; user-JWT client (RLS) + explicit filter | SAFE |
| POST | `/api/students/` | TPO (role `college`, linked to a college) | W: admin_events, students | `college_id` from caller's profile row; user-JWT client (RLS) + explicit filter | SAFE |
| PUT | `/api/students/bulk-placement-status` | TPO (role `college`, linked to a college) | W: admin_events, students | `college_id` from caller's profile row; user-JWT client (RLS) + explicit filter | SAFE |
| GET | `/api/students/export` | TPO (role `college`, linked to a college) | R: students | `college_id` from caller's profile row; user-JWT client (RLS) + explicit filter | SAFE |
| POST | `/api/students/onboard` | TPO (role `college`, linked to a college) | R: colleges, profiles; W: admin_events, students | `college_id` from caller's profile row; user-JWT client (RLS) + explicit filter | SAFE |
| GET | `/api/students/{student_id}` | TPO (role `college`, linked to a college) | R: students | `college_id` from caller's profile row; user-JWT client (RLS) + explicit filter | SAFE |
| POST | `/api/students/{student_id}/block` | TPO (role `college`, linked to a college) | W: admin_events, profiles, students | `college_id` from caller's profile row; user-JWT client (RLS) + explicit filter | SAFE |
| POST | `/api/students/{student_id}/restrict` | TPO (role `college`, linked to a college) | W: admin_events, profiles, students | `college_id` from caller's profile row; user-JWT client (RLS) + explicit filter | SAFE |
| POST | `/api/students/{student_id}/unblock` | TPO (role `college`, linked to a college) | W: admin_events, profiles, students | `college_id` from caller's profile row; user-JWT client (RLS) + explicit filter | SAFE |
| PUT | `/api/students/{student_id}` | TPO (role `college`, linked to a college) | W: admin_events, students | `college_id` from caller's profile row; user-JWT client (RLS) + explicit filter | SAFE |
| DELETE | `/api/students/{student_id}` | TPO (role `college`, linked to a college) | W: admin_events, students | `college_id` from caller's profile row; user-JWT client (RLS) + explicit filter | SAFE |
| POST | `/api/students/upload` | TPO (role `college`, linked to a college) | W: admin_events, students | `college_id` from caller's profile row; user-JWT client (RLS) + explicit filter | SAFE |

### Company portal (`/company/*`)

| Method | Path | Who can call | Tables (R = read, W = write) | Scoping | Verdict |
|---|---|---|---|---|---|
| GET | `/company/ai-interviews/presets` | Company owner | none | company resolved from caller's `owner_id` | SAFE |
| POST | `/company/ai-interviews/draft-rubric` | Company owner | R: companies, jobs, rpc:consume_llm_quota | company resolved from caller's `owner_id` | SAFE |
| GET | `/company/ai-interviews` | Company owner | R: ai_interview_invites, ai_interview_templates, companies | company resolved from caller's `owner_id` | SAFE |
| POST | `/company/ai-interviews` | Company owner | R: companies, jobs; W: ai_interview_templates | company resolved from caller's `owner_id` | SAFE |
| GET | `/company/ai-interviews/{template_id}` | Company owner | R: ai_interview_invites, ai_interview_templates, companies | company resolved from caller's `owner_id`; job/drive/application ids checked against it | SAFE |
| PATCH | `/company/ai-interviews/{template_id}` | Company owner | R: ai_interview_invites, companies, jobs; W: ai_interview_templates | company resolved from caller's `owner_id`; job/drive/application ids checked against it | SAFE |
| DELETE | `/company/ai-interviews/{template_id}` | Company owner | R: companies; W: ai_interview_templates | company resolved from caller's `owner_id`; job/drive/application ids checked against it | SAFE |
| POST | `/company/ai-interviews/{template_id}/invites` | Company owner | R: ai_interview_templates, applications, companies, jobs, peer_preferences, profiles; W: ai_interview_invites | company resolved from caller's `owner_id`; job/drive/application ids checked against it | SAFE |
| GET | `/company/ai-interviews/{template_id}/invites` | Company owner | R: ai_interview_invites, ai_interview_templates, ai_voice_interview_reports, companies, profiles | company resolved from caller's `owner_id`; job/drive/application ids checked against it | SAFE |
| POST | `/company/ai-interviews/{template_id}/invites/{invite_id}/resend` | Company owner | R: ai_interview_templates, applications, companies, jobs, peer_preferences, profiles; W: ai_interview_invites | company resolved from caller's `owner_id`; job/drive/application ids checked against it | SAFE |
| DELETE | `/company/ai-interviews/{template_id}/invites/{invite_id}` | Company owner | R: ai_interview_templates, companies; W: ai_interview_invites | company resolved from caller's `owner_id`; job/drive/application ids checked against it | SAFE |
| POST | `/company/ai-interviews/{template_id}/invites/{invite_id}/retake` | Company owner | R: ai_interview_templates, applications, companies, jobs, profiles; W: ai_interview_invites, ai_voice_interview_sessions | company resolved from caller's `owner_id`; job/drive/application ids checked against it | SAFE |
| POST | `/company/ai-interviews/{template_id}/invites/{invite_id}/extend` | Company owner | R: ai_interview_templates, applications, companies, jobs, peer_preferences, profiles; W: ai_interview_invites | company resolved from caller's `owner_id`; job/drive/application ids checked against it | SAFE |
| GET | `/company/ai-interviews/{template_id}/applicants` | Company owner | R: ai_interview_invites, ai_interview_templates, applications, companies, jobs, profiles | company resolved from caller's `owner_id`; job/drive/application ids checked against it | SAFE |
| GET | `/company/ai-interviews/{template_id}/results` | Company owner | R: ai_interview_invites, ai_interview_templates, ai_voice_interview_integrity_events, ai_voice_interview_reports, companies, profiles | company resolved from caller's `owner_id`; job/drive/application ids checked against it | SAFE |
| GET | `/company/ai-interviews/{template_id}/results/{invite_id}` | Company owner | R: ai_interview_invites, ai_interview_templates, ai_voice_interview_integrity_events, ai_voice_interview_reports, ai_voice_interview_sessions, companies, profiles | company resolved from caller's `owner_id`; job/drive/application ids checked against it | SAFE |
| GET | `/company/ai-interviews/{template_id}/results/{invite_id}/turns` | Company owner | R: ai_interview_invites, ai_interview_templates, ai_voice_interview_reports, ai_voice_interview_turns, companies | company resolved from caller's `owner_id`; job/drive/application ids checked against it | SAFE |
| PUT | `/company/ai-interviews/{template_id}/results/{invite_id}/decision` | Company owner | R: ai_interview_templates, companies; W: ai_interview_invites, applications | company resolved from caller's `owner_id`; job/drive/application ids checked against it | SAFE |
| PUT | `/company/ai-interviews/{template_id}/results/{invite_id}/integrity-review` | Company owner | R: ai_interview_templates, companies; W: ai_interview_invites | company resolved from caller's `owner_id`; job/drive/application ids checked against it | SAFE |
| GET | `/company/jobs/{job_id}/applicants` | Company owner | R: application_analyses, applications, companies, jobs, profiles | company resolved from caller's `owner_id`; job/drive/application ids checked against it | SAFE |
| GET | `/company/jobs/{job_id}/applicants/{application_id}` | Company owner | R: application_analyses, application_screening_answers, applications, companies, job_screening_questions, jobs | company resolved from caller's `owner_id`; job/drive/application ids checked against it | SAFE |
| PATCH | `/company/jobs/{job_id}/applicants/{application_id}/status` | Company owner | R: companies, jobs; W: applications | company resolved from caller's `owner_id`; job/drive/application ids checked against it | SAFE |
| GET | `/company/oa/problems` | Company owner | R: companies, oa_problems | company resolved from caller's `owner_id` | SAFE |
| GET | `/company/oa/problems/{problem_id}` | Company owner | R: companies, oa_problem_solutions, oa_problem_tests, oa_problems | company resolved from caller's `owner_id`; job/drive/application ids checked against it | SAFE |
| GET | `/company/jobs/{job_id}/drives/{drive_id}/assessment` | Company owner | R: companies, job_drives, jobs, oa_assessments, oa_attempts, oa_invites, oa_questions, oa_sections | company resolved from caller's `owner_id`; job/drive/application ids checked against it | SAFE |
| PUT | `/company/jobs/{job_id}/drives/{drive_id}/assessment` | Company owner | R: companies, job_drives, jobs, oa_attempts, oa_invites, oa_problems; W: oa_assessments, oa_questions, oa_sections | company resolved from caller's `owner_id`; job/drive/application ids checked against it | SAFE |
| DELETE | `/company/jobs/{job_id}/drives/{drive_id}/assessment` | Company owner | R: companies, job_drives, jobs, oa_attempts; W: oa_assessments | company resolved from caller's `owner_id`; job/drive/application ids checked against it | SAFE |
| POST | `/company/jobs/{job_id}/drives/{drive_id}/assessment/invites` | Company owner | R: applications, companies, job_drives, jobs, oa_assessments, profiles; W: oa_invites | company resolved from caller's `owner_id`; job/drive/application ids checked against it | FIXED (F-09) — post-send update keyed by assessment too |
| GET | `/company/jobs/{job_id}/drives/{drive_id}/assessment/invites` | Company owner | R: applications, companies, job_drives, jobs, oa_assessments, oa_attempts, oa_invites, profiles | company resolved from caller's `owner_id`; job/drive/application ids checked against it | SAFE |
| POST | `/company/jobs/{job_id}/drives/{drive_id}/assessment/invites/{application_id}/resend` | Company owner | R: applications, companies, job_drives, jobs, oa_assessments, profiles; W: oa_invites | company resolved from caller's `owner_id`; job/drive/application ids checked against it | SAFE |
| DELETE | `/company/jobs/{job_id}/drives/{drive_id}/assessment/invites/{application_id}` | Company owner | R: companies, job_drives, jobs, oa_assessments, oa_attempts; W: oa_invites | company resolved from caller's `owner_id`; job/drive/application ids checked against it | SAFE |
| POST | `/company/jobs/{job_id}/drives/{drive_id}/assessment/remind` | Company owner | R: applications, companies, job_drives, jobs, oa_assessments, oa_attempts, profiles; W: oa_invites | company resolved from caller's `owner_id`; job/drive/application ids checked against it | SAFE |
| GET | `/company/jobs/{job_id}/drives/{drive_id}/assessment/results` | Company owner | R: applications, companies, job_drives, jobs, oa_assessments, oa_attempts, oa_feedback, oa_invites, profiles | company resolved from caller's `owner_id`; job/drive/application ids checked against it | SAFE |
| GET | `/company/jobs/{job_id}/drives/{drive_id}/assessment/results/{application_id}` | Company owner | R: applications, companies, job_drives, jobs, oa_answers, oa_assessments, oa_attempts, oa_events, oa_feedback, oa_invites, oa_problems, oa_questions, oa_sections, oa_submissions, profiles | company resolved from caller's `owner_id`; job/drive/application ids checked against it | FIXED (F-09) — invite lookup keyed by assessment too |
| GET | `/company/jobs/{job_id}/drives/{drive_id}/assessment/similarity` | Company owner | R: applications, companies, job_drives, jobs, oa_answers, oa_assessments, oa_attempts, oa_problems, oa_questions, oa_sections, oa_submissions, profiles | company resolved from caller's `owner_id`; job/drive/application ids checked against it | SAFE |
| GET | `/company/jobs/{job_id}/drives/{drive_id}/assessment/similarity/compare` | Company owner | R: applications, companies, job_drives, jobs, oa_answers, oa_assessments, oa_attempts, oa_problems, oa_questions, oa_sections, oa_submissions, profiles | company resolved from caller's `owner_id`; job/drive/application ids checked against it | SAFE |
| GET | `/company/jobs/{job_id}/drives/{drive_id}/assessment/results/{application_id}/snapshots` | Company owner | R: companies, job_drives, jobs, oa_assessments, oa_attempts, oa_questions, oa_sections, oa_snapshots | company resolved from caller's `owner_id`; job/drive/application ids checked against it | SAFE |
| GET | `/company/me` | Company owner | R: companies | company resolved from caller's `owner_id` | SAFE |
| PATCH | `/company/me` | Company owner | W: companies | company resolved from caller's `owner_id` | SAFE |
| POST | `/company/jobs/{job_id}/drives` | Company owner | R: colleges, companies, jobs; W: job_drive_rounds, job_drives | company resolved from caller's `owner_id`; job/drive/application ids checked against it | NEEDS REVIEW (F-07) — company may target any college by id |
| GET | `/company/jobs/{job_id}/drives` | Company owner | R: applications, colleges, companies, job_drive_rounds, job_drives, jobs, profiles | company resolved from caller's `owner_id`; job/drive/application ids checked against it | SAFE |
| GET | `/company/jobs/{job_id}/drives/{drive_id}` | Company owner | R: applications, colleges, companies, job_drive_rounds, job_drives, jobs, profiles | company resolved from caller's `owner_id`; job/drive/application ids checked against it | SAFE |
| PATCH | `/company/jobs/{job_id}/drives/{drive_id}` | Company owner | R: colleges, companies, job_drive_rounds, jobs; W: job_drives | company resolved from caller's `owner_id`; job/drive/application ids checked against it | SAFE |
| POST | `/company/jobs/{job_id}/drives/{drive_id}/publish` | Company owner | R: colleges, companies, job_drive_rounds, jobs; W: job_drives | company resolved from caller's `owner_id`; job/drive/application ids checked against it | SAFE |
| POST | `/company/jobs/{job_id}/drives/{drive_id}/close` | Company owner | R: colleges, companies, job_drive_rounds, jobs; W: job_drives | company resolved from caller's `owner_id`; job/drive/application ids checked against it | SAFE |
| POST | `/company/jobs/{job_id}/drives/{drive_id}/clone` | Company owner | R: colleges, companies, jobs; W: job_drive_rounds, job_drives | company resolved from caller's `owner_id`; job/drive/application ids checked against it | SAFE |
| POST | `/company/jobs/{job_id}/drives/{drive_id}/rounds` | Company owner | R: companies, job_drives, jobs; W: job_drive_rounds | company resolved from caller's `owner_id`; job/drive/application ids checked against it | SAFE |
| PATCH | `/company/jobs/{job_id}/drives/{drive_id}/rounds/{round_id}` | Company owner | R: companies, job_drives, jobs; W: job_drive_rounds | company resolved from caller's `owner_id`; job/drive/application ids checked against it | SAFE |
| GET | `/company/jobs/{job_id}/drives/{drive_id}/rounds/{round_id}/applicants round_applicants_route` | Public / own credentials | none | n/a (credentials in body / public) | SAFE |
| POST | `/company/jobs/{job_id}/drives/{drive_id}/rounds/{round_id}/applicants/{application_id}/status set_round_status_route` | Public / own credentials | none | n/a (credentials in body / public) | SAFE |
| POST | `/company/drive-templates` | Company owner | R: companies; W: company_drive_templates | company resolved from caller's `owner_id` | SAFE |
| GET | `/company/drive-templates` | Company owner | R: companies, company_drive_templates | company resolved from caller's `owner_id` | SAFE |
| POST | `/company/jobs/{job_id}/drives/{drive_id}/apply-template` | Company owner | R: colleges, companies, company_drive_templates, jobs; W: job_drive_rounds, job_drives | company resolved from caller's `owner_id`; job/drive/application ids checked against it | SAFE |
| GET | `/company/dashboard/funnel` | Company owner | R: application_round_results, applications, companies, job_drive_rounds | company resolved from caller's `owner_id` | SAFE |
| POST | `/company/jobs/draft-description` | Company owner | R: companies, rpc:consume_llm_quota | company resolved from caller's `owner_id` | SAFE |
| GET | `/company/jobs/options/colleges` | Company owner | R: colleges, companies | company resolved from caller's `owner_id` | SAFE |
| POST | `/company/jobs` | Company owner | R: applications, companies; W: job_screening_questions, job_skills, job_visible_colleges, job_weights, jobs, skills | company resolved from caller's `owner_id` | SAFE |
| GET | `/company/jobs` | Company owner | R: applications, companies, job_screening_questions, job_skills, job_visible_colleges, job_weights, jobs | company resolved from caller's `owner_id` | SAFE |
| GET | `/company/jobs/{job_id}` | Company owner | R: applications, companies, job_screening_questions, job_skills, job_visible_colleges, job_weights, jobs | company resolved from caller's `owner_id`; job/drive/application ids checked against it | SAFE |
| PATCH | `/company/jobs/{job_id}` | Company owner | R: applications, companies; W: job_screening_questions, job_skills, job_visible_colleges, job_weights, jobs, skills | company resolved from caller's `owner_id`; job/drive/application ids checked against it | SAFE |
| POST | `/company/jobs/{job_id}/publish` | Company owner | R: applications, companies, job_screening_questions, job_skills, job_visible_colleges, job_weights; W: jobs | company resolved from caller's `owner_id`; job/drive/application ids checked against it | SAFE |
| POST | `/company/jobs/{job_id}/close` | Company owner | R: applications, companies, job_screening_questions, job_skills, job_visible_colleges, job_weights; W: jobs | company resolved from caller's `owner_id`; job/drive/application ids checked against it | SAFE |
| POST | `/company/oa/problems` | Company owner | R: companies, rpc:consume_llm_quota; W: oa_problem_solutions, oa_problem_tests, oa_problems | company resolved from caller's `owner_id` | SAFE |
| PUT | `/company/oa/problems/{problem_id}` | Company owner | R: companies, oa_attempts, oa_questions, oa_sections, rpc:consume_llm_quota; W: oa_problem_solutions, oa_problem_tests, oa_problems | company resolved from caller's `owner_id`; job/drive/application ids checked against it | SAFE |
| POST | `/company/oa/problems/{problem_id}/clone` | Company owner | R: companies; W: oa_problem_solutions, oa_problem_tests, oa_problems | company resolved from caller's `owner_id`; job/drive/application ids checked against it | SAFE |
| DELETE | `/company/oa/problems/{problem_id}` | Company owner | R: companies, oa_attempts, oa_questions, oa_sections; W: oa_problems | company resolved from caller's `owner_id`; job/drive/application ids checked against it | SAFE |
| POST | `/company/roles` | Company owner | R: companies; W: job_roles | company resolved from caller's `owner_id` | SAFE |
| GET | `/company/roles` | Company owner | R: companies, job_roles | company resolved from caller's `owner_id` | SAFE |
| GET | `/company/roles/{role_id}` | Company owner | R: companies, job_roles | company resolved from caller's `owner_id`; job/drive/application ids checked against it | SAFE |
| PATCH | `/company/roles/{role_id}` | Company owner | R: companies; W: job_roles | company resolved from caller's `owner_id`; job/drive/application ids checked against it | SAFE |
| DELETE | `/company/roles/{role_id}` | Company owner | R: companies; W: job_roles | company resolved from caller's `owner_id`; job/drive/application ids checked against it | SAFE |
| POST | `/company/roles/{role_id}/publish` | Company owner | R: companies; W: job_roles | company resolved from caller's `owner_id`; job/drive/application ids checked against it | SAFE |
| POST | `/company/roles/{role_id}/archive` | Company owner | R: companies; W: job_roles | company resolved from caller's `owner_id`; job/drive/application ids checked against it | SAFE |

### Shared: auth and internal service routes

| Method | Path | Who can call | Tables (R = read, W = write) | Scoping | Verdict |
|---|---|---|---|---|---|
| POST | `/internal/ai-interview-reports` | Internal service (shared secret + HMAC) | R: ai_interview_templates, applications, companies, profiles; W: ai_interview_invites, ai_voice_interview_reports, ai_voice_interview_sessions | bearer secret, signed body, constant-time compare | SAFE |
| POST | `/internal/ai-interview-turns` | Internal service (shared secret + HMAC) | R: ai_voice_interview_sessions; W: ai_voice_interview_turns | bearer secret, signed body, constant-time compare | SAFE |
| POST | `/internal/ai-interview-integrity` | Internal service (shared secret + HMAC) | R: ai_voice_interview_sessions; W: ai_voice_interview_integrity_events | bearer secret, signed body, constant-time compare | SAFE |
| POST | `/internal/ai-interview/maintenance` | Internal service (shared secret + HMAC) | R: ai_interview_templates, companies, peer_preferences; W: ai_interview_invites, ai_voice_interview_reports, ai_voice_interview_sessions, ai_voice_interview_turns, peer_matchmaking_tickets, peer_scheduled_meetings, peer_user_flags, peer_user_reports | bearer secret, signed body, constant-time compare | SAFE |
| POST | `/auth/signup` | Public / own credentials | W: profiles | n/a (credentials in body / public) | SAFE — public; role limited to candidate/company |
| POST | `/auth/company-signup` | Public / own credentials | W: companies, profiles | n/a (credentials in body / public) | SAFE |
| POST | `/auth/login` | Public / own credentials | R: students; W: admin_events, profiles | n/a (credentials in body / public) | SAFE |
| POST | `/auth/refresh` | Public / own credentials | R: students; W: profiles | n/a (credentials in body / public) | SAFE |
| POST | `/auth/oauth-session` | Public / own credentials | R: students; W: admin_events, profiles | n/a (credentials in body / public) | SAFE |
| POST | `/auth/logout` | Public / own credentials | none | n/a (credentials in body / public) | SAFE |
| POST | `/auth/forgot` | Public / own credentials | none | n/a (credentials in body / public) | SAFE |
| POST | `/auth/otp/verify` | Public / own credentials | R: students; W: profiles | n/a (credentials in body / public) | SAFE |
| POST | `/auth/otp/resend` | Public / own credentials | none | n/a (credentials in body / public) | SAFE |
| POST | `/auth/reset` | Public / own credentials | none | n/a (credentials in body / public) | SAFE |
| POST | `/auth/set-password` | Any signed-in user (own data) | none | caller's own user id | SAFE |
| GET | `/auth/profile` | Any signed-in user (own data) | R: students; W: profiles | caller's own user id | FIXED (F-06) — metadata `collegeId` only believed when email is on that college's roster |
| PATCH | `/auth/profile` | Any signed-in user (own data) | R: students; W: colleges, profiles | caller's own user id | FIXED (F-01) — `collegeName` no longer sets `college_id`; see `services/college/membership.py` |
| POST | `/internal/peer/session-consent` | Internal service (shared secret + HMAC) | R: peer_matchmaking_tickets, peer_scheduled_meetings; W: peer_session_consents | bearer secret, signed body, constant-time compare | SAFE |
| POST | `/internal/peer/session-consent/check` | Internal service (shared secret + HMAC) | R: peer_session_consents | bearer secret, signed body, constant-time compare | SAFE |
| POST | `/internal/peer/onboarding/status` | Internal service (shared secret + HMAC) | W: peer_user_flags | bearer secret, signed body, constant-time compare | SAFE |
| POST | `/internal/peer/onboarding/seen` | Internal service (shared secret + HMAC) | W: peer_user_flags | bearer secret, signed body, constant-time compare | SAFE |
| POST | `/internal/peer/no-show` | Internal service (shared secret + HMAC) | W: peer_scheduled_meetings, peer_user_flags | bearer secret, signed body, constant-time compare | SAFE |
| POST | `/internal/peer-reports` | Internal service (shared secret + HMAC) | R: profiles; W: peer_interview_reports, peer_matchmaking_tickets, peer_scheduled_meetings | bearer secret, signed body, constant-time compare | SAFE |
| POST | `/internal/peer-safety/report` | Internal service (shared secret + HMAC) | R: peer_matchmaking_tickets, peer_scheduled_meetings, profiles; W: peer_blocks, peer_sanctions, peer_user_reports | bearer secret, signed body, constant-time compare | SAFE |
| POST | `/internal/peer/maintenance` | Internal service (shared secret + HMAC) | R: ai_interview_templates, companies, peer_preferences; W: ai_interview_invites, ai_voice_interview_reports, ai_voice_interview_sessions, ai_voice_interview_turns, peer_matchmaking_tickets, peer_scheduled_meetings, peer_user_flags, peer_user_reports | bearer secret, signed body, constant-time compare | SAFE |

## 3. RLS audit (after migrations 1 and 2)

39 tables and no views in `public`. **Every table has RLS enabled.** No policy is `using (true)`. Policies that do not mention a user or tenant are all one of: `auth.role() = 'service_role'` (backend only), reference data (`skills`), or the public company profile (A-01).

| Table | RLS | Policies (after migrations 1 and 2) |
|---|---|---|
| `admin_events` | on | — (no policy: only `service_role` reaches it) |
| `admin_user_permissions` | on | — (no policy: only `service_role` reaches it) |
| `ai_interview_sessions` | on | `ai_interview_sessions_student_read` (select) |
| `analysis_feedback` | on | `service_role_all_analysis_feedback` (all) |
| `application_analyses` | on | `application_analyses_company_read` (select); `application_analyses_student_read` (select) |
| `application_round_results` | on | `arr_company_manage` (all); `arr_student_read` (select) |
| `application_screening_answers` | on | `asa_company_read` (select); `asa_student_read` (select) |
| `applications` | on | `applications_company_read` (select); `applications_company_update` (update); `applications_student_read` (select) |
| `college_consents` | on | `college_consents_own` (all) |
| `college_contacts` | on | `college_contacts_own` (all) |
| `college_platform_intent` | on | `college_platform_intent_own` (all) |
| `colleges` | on | `colleges_college_read` (select) |
| `companies` | on | `authenticated_read_companies` (select); `company_owner_all` (all) |
| `company_consents` | on | `company_consents_own` (all) |
| `company_contacts` | on | `company_contacts_own` (all) |
| `company_drive_templates` | on | `drive_templates_company` (all) |
| `company_drives` | on | `company_drives_college_all` (all) |
| `company_hiring_intent` | on | `company_hiring_intent_own` (all) |
| `departments` | on | `departments_college_all` (all) |
| `job_drive_rounds` | on | `job_drive_rounds_company` (all); `job_drive_rounds_student_read` (select) |
| `job_drives` | on | `job_drives_company_manage` (all); `job_drives_student_read` (select) |
| `job_screening_questions` | on | `jsq_company` (all); `jsq_student_read` (select) |
| `job_skills` | on | `job_skills_company` (all); `job_skills_student_read` (select) |
| `job_visible_colleges` | on | `job_visible_colleges_company` (all); `job_visible_colleges_student_read` (select) |
| `job_weights` | on | `job_weights_company` (all) |
| `jobs` | on | `jobs_company_manage` (all); `jobs_student_read_live` (select) |
| `model_versions` | on | `service_role_all_model_versions` (all) |
| `peer_blocks` | on | `blocker_select_own_peer_blocks` (select); `service_role_all_peer_blocks` (all) |
| `peer_interview_reports` | on | `service_role_all_peer_interview_reports` (all); `student_select_own_peer_interview_reports` (select) |
| `peer_matchmaking_tickets` | on | `service_role_all_peer_mm` (all); `student_select_own_peer_mm` (select) |
| `peer_sanctions` | on | `service_role_all_peer_sanctions` (all); `student_select_own_peer_sanctions` (select) |
| `peer_scheduled_meetings` | on | `service_role_all_peer_scheduled` (all); `student_select_own_peer_scheduled` (select) |
| `peer_user_reports` | on | `reporter_select_own_peer_user_reports` (select); `service_role_all_peer_user_reports` (all) |
| `profiles` | on | `profiles_select_own` (select); `profiles_update_own` (update) |
| `resume_analyses` | on | `service_role_all_resume_analyses` (all) |
| `score_verifications` | on | `score_verifications_college_all` (all) |
| `skills` | on | `skills_read` (select) |
| `students` | on | `students_college_all` (all) |
| `test_batches` | on | `service_role_all_test_batches` (all) |

Cross-college / cross-user checks, all proved against real Postgres in `test_tenant_isolation_sql.py`:

| Check | Result |
|---|---|
| TPO of A reads college B's row in each of the 7 tenant tables and `colleges` | none |
| TPO of A inserts / updates / moves / deletes into college B on each of those tables | `42501` or 0 rows |
| Student of A, a company, a delegated admin with no grants, `anon` read or write any college tenant table | none |
| Company X reads / writes company Y's contacts, hiring intent, consents, applications | none |
| Student reads another student's application or profile | none |
| Student writes `applications`, `application_screening_answers`, `ai_interview_sessions` | refused |
| Any role re-links its own `profiles.college_id` (or creates a profile with one) from the browser | `42501` |
| SECURITY DEFINER functions callable by `anon`/`authenticated` (non-trigger) | only `current_college_id`, `current_company_id`, `is_admin` (each reads only the caller's identity) |
| `claim_peer_matchmaking_ticket`, every `admin_*` function | not executable by `anon` / `authenticated` |
| `company-logos` storage: write outside own folder, by a student / TPO / admin / anon | refused |

Policies that trust a user-editable column: none found. Policies resolve identity only through `auth.uid()` and the `profiles` row (`current_college_id()` / `current_company_id()` / `is_admin()`), never through `user_metadata`.

## 4. What changed

**Code**

- `backend/app/services/college/membership.py` (new): the one place that decides what may set `profiles.college_id`. A college is *managed* when it has a TPO account or any roster row. Joining a managed college needs the candidate's email on that college's roster (what the TPO's invite is built from); a college nobody administers can still be picked by name; once a candidate belongs to a managed college only an admin or the onboarding invite changes it; a TPO's link is never changed by the TPO.
- `backend/app/routers/shared/auth.py`: `PATCH /auth/profile` still saves the typed `collegeName` as text but no longer turns it into `college_id` except as above; `_ensure_profile` only believes a metadata `collegeId` when the email is on that college's roster.
- `backend/app/routers/company/drives.py`: `set_round_status_route` returns 404 for an application whose student belongs to a different college than the drive.
- `backend/app/routers/company/assessment.py`: the two `oa_invites` accesses are keyed by assessment as well as application.

**Migrations (run in this order, after everything already applied)**

1. `backend/db/college_rls_admin_hardening_migration.sql`: drops `is_admin() or` from the eight college tenant policies.
2. `backend/db/tenant_isolation_hardening_migration.sql`: freezes `college_id` for every role in the guard trigger (and refuses a browser-created profile that already carries one); makes the three student application policies select-only; revokes the SECURITY DEFINER rpcs from `public`/`anon`/`authenticated` and grants them to `service_role`.

Both are idempotent (re-runnable) and additive; neither edits an applied migration. Roll back by recreating the old policies from the files named in §1.

## 5. Behaviour changes to know about

1. **A student who types the name of a college that has a TPO or roster, and whose sign-up email is not on that roster, is no longer linked to it.** Their `college_name` is saved, but they no longer see that college's restricted jobs and campus drives until the TPO adds their email to the roster (then they re-save their college in the profile) or an admin links them. Students who were invited by their TPO, or whose email is already on the roster, are unaffected, as is anyone picking a college nobody administers. Existing profiles are not touched.
2. Students can no longer write `applications` / screening answers / interview sessions straight through PostgREST. The frontend never did; all writes already go through the backend.
3. College RLS no longer lets any `admin` read tenant tables through PostgREST. The Admin Portal reads them through the backend (service role), which is unchanged.

## 6. Not fixed, with reasons

- **F-07** Needs a product rule: who may a company run a drive for? The smallest safe change is "only colleges that have invited that company, or that appear in the job's `job_visible_colleges`"; that needs an invitation concept the schema does not have yet.
- **F-11** Make score columns write-protected for college users: move score writes behind the backend or a column-level trigger, as was done for `profiles`.
- **F-12** Break the policy cycle with a SECURITY DEFINER helper (as `current_college_id()` does) before anything starts reading `jobs` through PostgREST.
- **F-13** Switch the PeerMeet routes to `require_candidate_role` if PeerMeet is meant for students only. Not done here because it changes who may call an existing route, which is a product decision.
- `backend/tests/test_admin_portal_sql.py` has two failures that exist on the base branch too (the admin backfill-to-Super-Admin cases); unrelated to this work.

## 7. Not verified

- The policies **on the live Supabase project**. The tests prove what the repo's SQL does on a scratch Postgres; whether the live project has applied every migration, or carries hand-made policies or grants, is not visible from here. Run §8 against staging.
- Real JWTs through real PostgREST. The scratch tests set the caller via `request.jwt.claim.sub` / `.role`, which is how PostgREST does it, but the PostgREST layer itself, Supabase's storage schema (a minimal stub is used) and Supabase's default grants are not exercised.
- `can_read_ai_interview_turns` only exists once `db/ai_interview_turns_migration.sql` is applied; migration 2 revokes it when present.

## 8. Ten-minute manual check on staging (two college accounts)

Needs two TPO accounts (College A, College B), each with at least one student, and one student account in each college. Use a private window per account.

1. **Apply** migration 1, then migration 2, in the Supabase SQL editor. Both should say "Success". Run them a second time to confirm they re-run cleanly.
2. **TPO A cannot become B (F-01).** Signed in as TPO A, open Profile, change the college name to College B's exact name, save, reload. You should still see only A's students and drives.
3. **IDs from the other college.** Copy a student id from TPO B's list. As TPO A, open `/students/<that id>` (or call `GET /api/students/<id>` from the browser's network tab). Expect 404. Try the same with a drive id and a department id.
4. **Student cannot switch (F-01/F-03).** As a student of A, set the college name to B in the profile and save. They must still see A's restricted jobs only. In the browser console, a direct `PATCH` of `profiles` with `college_id` through the Supabase URL must return a `42501` error.
5. **Roster rule (behaviour change 1).** Sign up a new student with an email *not* on A's roster, choose College A in the profile. They should not see A's campus drives. Ask TPO A to add that email to the roster; the student re-saves their college in the profile and is linked.
6. **Company isolation.** As company X, open an applicant URL of company Y's job: expect "not found". Shortlist/reject a student in a drive of college A who belongs to college B (use the API): expect 404.
7. **Admin with no grants.** Sign in as a delegated admin with no permissions; the College Portal tables must show nothing, and `/admin/colleges` must say "Missing permission".
8. **Anon.** With only the anon key, `GET <supabase>/rest/v1/students?select=*` returns `[]` or `401`; `POST <supabase>/rest/v1/rpc/claim_peer_matchmaking_ticket` returns a permission error.
9. **Sanity.** TPO A can still add a student, edit a drive and see the dashboard; a student can still apply to a job.

If any of 2–8 behaves differently, stop and send the response body (no tokens) back.
