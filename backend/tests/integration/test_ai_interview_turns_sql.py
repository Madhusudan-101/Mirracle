"""SQL: db/ai_interview_turns_migration.sql on a THROWAWAY PostgreSQL - the table's constraints, and who may
read the real transcript (the candidate for practice interviews only, a company for its own interviews only).

Skipped unless AI_TURNS_TEST_DATABASE_URL points at a scratch server you can create databases on
(never Supabase), e.g.

    AI_TURNS_TEST_DATABASE_URL=postgresql://postgres@localhost:5432/postgres pytest tests/integration/test_ai_interview_turns_sql.py
"""
import os
import re
from urllib.parse import urlparse, urlunparse

import pytest

URL = os.environ.get("AI_TURNS_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="set AI_TURNS_TEST_DATABASE_URL to a scratch Postgres")

BACKEND = os.path.join(os.path.dirname(__file__), "..", "..")
DB = "ai_turns_test"

# The same Supabase-compatible prelude the admin-portal SQL test uses (roles, auth schema).
PRELUDE = re.search(
    r'PRELUDE = """(.*?)"""',
    open(os.path.join(BACKEND, "tests", "test_admin_portal_sql.py")).read(), re.S,
).group(1)

MIGRATIONS = [
    "db/migrations.sql", "incremental_migration.sql", "incremental_migration_candidate_profile.sql",
    "db/company_migration.sql", "db/company_onboarding_migration.sql", "db/resume_analysis_migration.sql",
    "db/jobs_and_applications_migration.sql", "db/jobs_eligibility_migration.sql",
    "db/college_onboarding_migration.sql", "db/job_drives_migration.sql",
    "db/ai_voice_interview_migration.sql", "db/ai_interview_integrity_migration.sql",
    "db/ai_interview_hiring_migration.sql", "db/ai_interview_lifecycle_migration.sql",
    "db/ai_interview_grading_migration.sql", "db/ai_interview_turns_migration.sql",
]

CAND, OTHER, HR1, HR2 = (f"00000000-0000-0000-0000-00000000000{i}" for i in range(1, 5))
CO1, CO2 = "c1000000-0000-0000-0000-000000000001", "c2000000-0000-0000-0000-000000000002"
TPL, INV = "a1000000-0000-0000-0000-000000000001", "b1000000-0000-0000-0000-000000000001"

FIXTURE = f"""
insert into auth.users (id, email) values
  ('{CAND}','cand@x.test'),('{OTHER}','other@x.test'),('{HR1}','hr1@x.test'),('{HR2}','hr2@x.test');
insert into public.profiles (id, email, role) values
  ('{CAND}','cand@x.test','candidate'),('{OTHER}','other@x.test','candidate'),
  ('{HR1}','hr1@x.test','company'),('{HR2}','hr2@x.test','company');
insert into public.companies (id, owner_id, name, industry, size) values
  ('{CO1}','{HR1}','Acme','tech','1-10'),('{CO2}','{HR2}','Rival','tech','1-10');
insert into public.ai_interview_templates (id, company_id, created_by, title, role_title)
  values ('{TPL}','{CO1}','{HR1}','Round 1','Engineer');
insert into public.ai_interview_invites (id, template_id, company_id, invited_by, email, student_id, expires_at)
  values ('{INV}','{TPL}','{CO1}','{HR1}','cand@x.test','{CAND}', now() + interval '7 days');
-- room-practice: the candidate's own practice interview. room-company: a company interview they took.
insert into public.ai_voice_interview_sessions (room_id, student_id, domain, audio_consent) values
  ('room-practice','{CAND}','dsa', true), ('room-other','{OTHER}','dsa', true);
insert into public.ai_voice_interview_sessions (room_id, student_id, domain, invite_id, audio_consent) values
  ('room-company','{CAND}','custom','{INV}', true);
insert into public.ai_voice_interview_turns (room_id, student_id, turn_index, speaker, text, spoken_at) values
  ('room-practice','{CAND}',0,'interviewer','Hello', now()), ('room-practice','{CAND}',1,'candidate','Hi', now()),
  ('room-other','{OTHER}',0,'candidate','someone else', now()),
  ('room-company','{CAND}',0,'interviewer','Welcome', now()), ('room-company','{CAND}',1,'candidate','Thanks', now());
"""


@pytest.fixture(scope="module")
def dsn():
    assert "supabase" not in URL.lower(), "refusing to create/drop databases on Supabase"
    import psycopg2
    admin = psycopg2.connect(URL)
    admin.autocommit = True
    with admin.cursor() as cur:
        cur.execute(f"drop database if exists {DB}")
        cur.execute(f"create database {DB}")
    test_dsn = urlunparse(urlparse(URL)._replace(path=f"/{DB}"))
    conn = psycopg2.connect(test_dsn)
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute(PRELUDE)
        for m in MIGRATIONS:
            cur.execute(open(os.path.join(BACKEND, m)).read())
        cur.execute(open(os.path.join(BACKEND, MIGRATIONS[-1])).read())     # idempotent: twice is fine
        cur.execute(FIXTURE)
    conn.close()
    yield test_dsn
    with admin.cursor() as cur:
        cur.execute(f"drop database if exists {DB}")
    admin.close()


def as_user(dsn, role, sub, sql, params=()):
    """Run `sql` the way PostgREST would: as `role`, with auth.uid() = sub. Returns the rows."""
    import psycopg2
    conn = psycopg2.connect(dsn)
    try:
        with conn, conn.cursor() as cur:
            cur.execute(f"set local role {role}")
            cur.execute("select set_config('request.jwt.claim.sub', %s, true), set_config('request.jwt.claim.role', %s, true)",
                        (sub or "", role))
            cur.execute(sql, params)
            return cur.fetchall() if cur.description else cur.rowcount
    finally:
        conn.close()


def rooms(dsn, role, sub):
    return sorted({r[0] for r in as_user(dsn, role, sub, "select room_id from public.ai_voice_interview_turns")})


# ── who can read what ───────────────────────────────────────────────

def test_candidate_reads_only_their_own_practice_turns(dsn):
    assert rooms(dsn, "authenticated", CAND) == ["room-practice"]            # not room-other, not their company interview
    assert rooms(dsn, "authenticated", OTHER) == ["room-other"]


def test_company_reads_turns_only_for_interviews_it_owns(dsn):
    assert rooms(dsn, "authenticated", HR1) == ["room-company"]              # its own invite, not practice sessions
    assert rooms(dsn, "authenticated", HR2) == []                            # a different company sees nothing


def test_anonymous_sees_nothing(dsn):
    assert rooms(dsn, "anon", None) == []


def test_service_role_sees_everything(dsn):
    assert rooms(dsn, "service_role", None) == ["room-company", "room-other", "room-practice"]


def test_nobody_but_the_service_role_can_write(dsn):
    import psycopg2
    for who in (CAND, HR1):
        for sql in (
            "insert into public.ai_voice_interview_turns (room_id, student_id, turn_index, speaker, text, spoken_at) "
            f"values ('room-practice','{CAND}',9,'candidate','forged', now())",
        ):
            with pytest.raises(psycopg2.Error):
                as_user(dsn, "authenticated", who, sql)
        # RLS hides rows from UPDATE/DELETE, so these touch zero rows rather than raising.
        assert as_user(dsn, "authenticated", who, "update public.ai_voice_interview_turns set text = 'x'") == 0
        assert as_user(dsn, "authenticated", who, "delete from public.ai_voice_interview_turns") == 0
    assert rooms(dsn, "service_role", None) == ["room-company", "room-other", "room-practice"]


# ── the table's own rules ───────────────────────────────────────────

def test_a_turn_index_is_unique_per_room_so_a_resend_updates_in_place(dsn):
    import psycopg2
    ins = ("insert into public.ai_voice_interview_turns (room_id, student_id, turn_index, speaker, text, spoken_at) "
           "values ('room-practice', %s, 1, 'candidate', %s, now())")
    with pytest.raises(psycopg2.errors.UniqueViolation):
        as_user(dsn, "service_role", None, ins, (CAND, "dup"))
    upsert = ins + " on conflict (room_id, turn_index) do update set text = excluded.text returning text"
    assert as_user(dsn, "service_role", None, upsert, (CAND, "Hi again")) == [("Hi again",)]
    assert as_user(dsn, "service_role", None,
                   "select count(*) from public.ai_voice_interview_turns where room_id = 'room-practice'") == [(2,)]


@pytest.mark.parametrize("values", [
    "'room-practice', {c}, 5, 'system', 'x', now()",                  # speaker must be candidate / interviewer
    "'room-practice', {c}, 5, 'candidate', '', now()",                # no empty turns
    "'room-practice', {c}, 5, 'candidate', repeat('x', 5001), now()", # one turn is capped
    "'room-practice', {c}, -1, 'candidate', 'x', now()",              # index range
    "'room-practice', {c}, 1000, 'candidate', 'x', now()",
    "'no-such-room', {c}, 5, 'candidate', 'x', now()",                # must belong to a real session
])
def test_bad_rows_are_rejected(dsn, values):
    import psycopg2
    sql = ("insert into public.ai_voice_interview_turns (room_id, student_id, turn_index, speaker, text, spoken_at) "
           "values (" + values.format(c=f"'{CAND}'") + ")")
    with pytest.raises(psycopg2.Error):
        as_user(dsn, "service_role", None, sql)


def test_turns_go_when_their_session_goes(dsn):
    as_user(dsn, "service_role", None, "delete from public.ai_voice_interview_sessions where room_id = 'room-other'")
    assert "room-other" not in rooms(dsn, "service_role", None)


def test_the_report_records_where_its_transcript_came_from(dsn):
    import psycopg2
    ins = ("insert into public.ai_voice_interview_reports (room_id, student_id, domain, transcript_source) "
           "values ('room-practice', %s, 'dsa', %s)")
    with pytest.raises(psycopg2.errors.CheckViolation):
        as_user(dsn, "service_role", None, ins, (CAND, "guess"))
    assert as_user(dsn, "service_role", None, ins + " returning transcript_source", (CAND, "verbatim")) == [("verbatim",)]
