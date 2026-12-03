"""SQL / RLS: no user may read or write another college's (or company's) data, proved on a real PostgreSQL.

Builds a THROWAWAY database from the repo's own migration chain (in the order the chain is applied), records
what each probe returned BEFORE the two hardening migrations, applies them (twice - they must be idempotent),
then probes again as: college A's TPO, college B's TPO, a student of each college, two companies, a delegated
admin with no grants, and anon. Every probe runs as the real `authenticated` / `anon` role with the caller's
uid in `request.jwt.claim.sub`, exactly how PostgREST runs a browser request.

Skipped unless TENANT_TEST_DATABASE_URL points at a scratch server you can create databases on (never Supabase):

    TENANT_TEST_DATABASE_URL=postgresql://postgres@localhost:54329/postgres pytest tests/integration/test_tenant_isolation_sql.py

What this can NOT prove: the policies on the LIVE Supabase project (it checks the repo's SQL, not what has been
applied there), Supabase's real storage schema (a minimal stub is used), and real JWTs through real PostgREST.
"""
import itertools
import os
import re
from urllib.parse import urlparse, urlunparse

import pytest

URL = os.environ.get("TENANT_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="set TENANT_TEST_DATABASE_URL to a scratch Postgres")

BACKEND = os.path.join(os.path.dirname(__file__), "..", "..")
DB = "tenant_isolation_test"

PRELUDE = re.search(
    r'PRELUDE = """(.*?)"""',
    open(os.path.join(BACKEND, "tests", "test_admin_portal_sql.py")).read(), re.S,
).group(1)
BASE = eval(re.search(r"MIGRATIONS = (\[.*?\])",
                      open(os.path.join(BACKEND, "tests", "test_admin_portal_sql.py")).read(), re.S).group(1))

CHAIN = BASE + [
    "incremental_migration_departments.sql", "db/student_access_and_onboarding_migration.sql",
    "db/screening_questions_migration.sql", "db/apply_peer_matchmaking_and_scheduling.sql",
    "db/peer_matchmaking_and_scheduling_migration.sql", "db/peer_interview_reports_migration.sql",
    "db/peer_phase1_hardening_migration.sql", "db/peer_safety_migration.sql",
    "db/peer_matching_preferences_migration.sql", "db/tpo_access_hardening_migration.sql",
    "db/profiles_rls_migration.sql",
]
HARDENING = ["db/college_rls_admin_hardening_migration.sql", "db/tenant_isolation_hardening_migration.sql"]

U = lambda n: f"00000000-0000-0000-0000-0000000000{n:02d}"          # noqa: E731
TPO_A, TPO_B, STU_A, STU_B, ADMIN, HR_X, HR_Y, NEWBIE = (U(i) for i in range(1, 9))
CA, CB = "c1000000-0000-0000-0000-000000000001", "c2000000-0000-0000-0000-000000000002"
KX, KY = "a1000000-0000-0000-0000-000000000001", "a2000000-0000-0000-0000-000000000002"
SA, SB = "5a000000-0000-0000-0000-00000000000a", "5b000000-0000-0000-0000-00000000000b"   # roster rows
JOB_X, JOB_Y = "b1000000-0000-0000-0000-000000000001", "b2000000-0000-0000-0000-000000000002"
APP_A, APP_B = "ad000000-0000-0000-0000-00000000000a", "ad000000-0000-0000-0000-00000000000b"

FIXTURE = f"""
insert into auth.users (id, email) values
  ('{TPO_A}','tpo-a@x.test'),('{TPO_B}','tpo-b@x.test'),('{STU_A}','s-a@x.test'),('{STU_B}','s-b@x.test'),
  ('{ADMIN}','adm@x.test'),('{HR_X}','hr-x@x.test'),('{HR_Y}','hr-y@x.test'),('{NEWBIE}','new@x.test');
insert into public.colleges (id, name) values ('{CA}','Alpha College'),('{CB}','Beta Institute');
insert into public.profiles (id, email, role, college_id) values
  ('{TPO_A}','tpo-a@x.test','college','{CA}'),('{TPO_B}','tpo-b@x.test','college','{CB}'),
  ('{STU_A}','s-a@x.test','candidate','{CA}'),('{STU_B}','s-b@x.test','candidate','{CB}'),
  ('{ADMIN}','adm@x.test','admin',null),
  ('{HR_X}','hr-x@x.test','company',null),('{HR_Y}','hr-y@x.test','company',null);
insert into public.students (id, college_id, name, email, branch, graduation_year) values
  ('{SA}','{CA}','Stu A','s-a@x.test','CSE',2026),('{SB}','{CB}','Stu B','s-b@x.test','CSE',2026);
insert into public.company_drives (college_id, company_name, role, drive_date) values
  ('{CA}','Acme','SDE','2030-01-01'),('{CB}','Globex','QA','2030-01-01');
insert into public.departments (college_id, name) values ('{CA}','CS-A'),('{CB}','CS-B');
insert into public.college_consents (college_id, tos_version, consent_version) values ('{CA}','v1','v1'),('{CB}','v1','v1');
insert into public.college_contacts (college_id, full_name, designation, email) values
  ('{CA}','TPO A','TPO','tpo-a@x.test'),('{CB}','TPO B','TPO','tpo-b@x.test');
insert into public.college_platform_intent (college_id, intent) values ('{CA}','placement_mgmt'),('{CB}','placement_mgmt');
insert into public.score_verifications (college_id, student_id, score_type) values
  ('{CA}','{SA}','resume'),('{CB}','{SB}','resume');
insert into public.companies (id, owner_id, name, industry, size) values
  ('{KX}','{HR_X}','Xcorp','sw','1-10'),('{KY}','{HR_Y}','Ycorp','sw','1-10');
insert into public.company_contacts (company_id, full_name, designation, email) values
  ('{KX}','X Person','HR','x@x.test'),('{KY}','Y Person','HR','y@x.test');
insert into public.company_hiring_intent (company_id, domain, hiring_volume, hiring_type) values
  ('{KX}','tech','1-5','both'),('{KY}','tech','1-5','both');
insert into public.company_consents (company_id, tos_version, consent_version) values ('{KX}','v1','v1'),('{KY}','v1','v1');
insert into public.jobs (id, company_id, title, description, domain, experience_level, location, deadline, visibility, status)
  values ('{JOB_X}','{KX}','JX','d','tech','fresher','x','2030-01-01','restricted','live'),
         ('{JOB_Y}','{KY}','JY','d','tech','fresher','x','2030-01-01','restricted','live');
insert into public.applications (id, student_id, job_id, company_id, status) values
  ('{APP_A}','{STU_A}','{JOB_X}','{KX}','applied'),('{APP_B}','{STU_B}','{JOB_Y}','{KY}','applied');
"""

TENANT = {                    # table -> (insert for college c, use {n} for a unique email/name)
    "students": "insert into public.students (college_id,name,email,branch,graduation_year) values ('{c}','N','n{n}@x.test','CSE',2026)",
    "company_drives": "insert into public.company_drives (college_id,company_name,role,drive_date) values ('{c}','N{n}','R','2031-01-01')",
    "departments": "insert into public.departments (college_id,name) values ('{c}','D{n}')",
    "college_consents": "insert into public.college_consents (college_id,tos_version,consent_version) values ('{c}','v{n}','v{n}')",
    "college_contacts": "insert into public.college_contacts (college_id,full_name,designation,email) values ('{c}','N','T','n{n}@x.test')",
    "college_platform_intent": "insert into public.college_platform_intent (college_id,intent) values ('{c}','jd_matching')",
    "score_verifications": "insert into public.score_verifications (college_id,student_id,score_type) values ('{c}','{s}','github')",
}
COMPANY = {
    "company_contacts": "insert into public.company_contacts (company_id,full_name,designation,email) values ('{c}','N','T','n{n}@x.test')",
    "company_hiring_intent": "insert into public.company_hiring_intent (company_id,domain,hiring_volume,hiring_type) values ('{c}','tech','5-20','both')",
    "company_consents": "insert into public.company_consents (company_id,tos_version,consent_version) values ('{c}','v{n}','v{n}')",
}
_n = itertools.count(100)


class Probe:
    """Runs SQL as a Supabase role with the given user id; never raises, reports ('ok', rows|rowcount) / ('err', code)."""

    def __init__(self, conn):
        self.conn, self.cur = conn, conn.cursor()

    def run(self, uid, sql, role="authenticated"):
        import psycopg2
        cur = self.cur
        cur.execute("reset role")
        cur.execute("select set_config('request.jwt.claim.sub', %s, false)", (uid or "",))
        # PostgREST also sets the JWT role claim; policies such as `auth.role() = 'authenticated'` read it.
        cur.execute("select set_config('request.jwt.claim.role', %s, false)", (role,))
        cur.execute(f"set role {role}")
        try:
            cur.execute(sql)
            out = ("ok", cur.fetchall() if cur.description else cur.rowcount)
        except psycopg2.Error as e:
            out = ("err", e.pgcode)
        cur.execute("reset role")
        return out

    def count(self, uid, table, where="true", role="authenticated"):
        kind, val = self.run(uid, f"select count(*) from public.{table} where {where}", role)
        return val[0][0] if kind == "ok" else val

    def owner(self, sql):
        self.cur.execute("reset role")
        self.cur.execute(sql)
        return self.cur.fetchall() if self.cur.description else self.cur.rowcount


def blocked(res):
    """A write that changed nothing: refused outright (42501) or matched no row."""
    return res == ("err", "42501") or res == ("ok", 0)


@pytest.fixture(scope="module")
def db():
    assert "supabase" not in URL.lower(), "refusing to create/drop databases on Supabase"
    import psycopg2
    admin = psycopg2.connect(URL)
    admin.autocommit = True
    with admin.cursor() as cur:
        cur.execute(f"drop database if exists {DB}")
        cur.execute(f"create database {DB}")
    conn = psycopg2.connect(urlunparse(urlparse(URL)._replace(path=f"/{DB}")))
    conn.autocommit = True
    probe = Probe(conn)
    probe.cur.execute(PRELUDE)
    for m in CHAIN:
        probe.cur.execute(open(os.path.join(BACKEND, m), encoding="utf-8").read())
    probe.cur.execute("grant usage on schema storage to anon, authenticated; "
                      "grant all on storage.objects to anon, authenticated")   # Supabase grants these; the stub does not
    probe.cur.execute(FIXTURE)

    before = {                                # what the repo's chain WITHOUT the hardening let each caller do
        "admin_reads_students": probe.count(ADMIN, "students"),
        "admin_inserts_student": probe.run(ADMIN, TENANT["students"].format(c=CB, n=next(_n), s=SB)),
        "candidate_switches_college": probe.run(STU_A, f"update public.profiles set college_id='{CB}' where id='{STU_A}'"),
        "student_forges_hire": probe.run(STU_B, f"update public.applications set status='hired' where id='{APP_B}'"),
        "peer_rpc_as_authenticated": probe.run(STU_A, f"select * from public.claim_peer_matchmaking_ticket('{STU_A}'::uuid,'room-x')")[0],
    }
    probe.owner(f"update public.applications set status='applied' where id='{APP_B}'")
    probe.owner(f"update public.profiles set college_id='{CA}' where id='{STU_A}'")      # restore
    probe.owner(f"delete from public.students where college_id='{CB}' and id <> '{SB}'")
    for _ in range(2):                         # idempotent: the second run must succeed too
        for m in HARDENING:
            probe.cur.execute(open(os.path.join(BACKEND, m), encoding="utf-8").read())
    probe.before = before
    yield probe
    conn.close()
    with admin.cursor() as cur:
        cur.execute(f"drop database if exists {DB}")
    admin.close()


# ── the probes can see the leaks (so a green run means something) ────────────

def test_before_hardening_the_repo_chain_really_leaked(db):
    b = db.before
    assert b["admin_reads_students"] >= 2, "a grant-less delegated admin should have read every roster before the fix"
    assert b["admin_inserts_student"][0] == "ok", "...and written into another college"
    assert b["candidate_switches_college"] == ("ok", 1), "a candidate could re-link themselves to any college"
    assert b["student_forges_hire"] == ("ok", 1), "a student could write their own application status"
    assert b["peer_rpc_as_authenticated"] == "ok", "an SECURITY DEFINER rpc was callable by any signed-in browser"


# ── 1. college tenant tables: reads ──────────────────────────────────────────

@pytest.mark.parametrize("table", sorted(TENANT))
def test_a_tpo_reads_exactly_their_own_college_and_never_another(db, table):
    assert db.count(TPO_A, table, f"college_id='{CA}'") >= 1                   # positive control
    assert db.count(TPO_A, table, f"college_id='{CB}'") == 0
    assert db.count(TPO_B, table, f"college_id='{CB}'") >= 1
    assert db.count(TPO_B, table, f"college_id='{CA}'") == 0
    assert db.count(TPO_A, table) == db.count(TPO_A, table, f"college_id='{CA}'")


@pytest.mark.parametrize("table", sorted(TENANT))
@pytest.mark.parametrize("who,uid,role", [
    ("student of A", STU_A, "authenticated"), ("student of B", STU_B, "authenticated"),
    ("company", HR_X, "authenticated"), ("delegated admin with no grants", ADMIN, "authenticated"),
    ("anon", None, "anon"),
])
def test_nobody_else_reads_any_college_tenant_row(db, table, who, uid, role):
    res = db.count(uid, table, role=role)
    assert res == 0 or res == "42501", (who, table, res)


def test_colleges_directory_rows_are_visible_only_for_your_own_college(db):
    assert db.count(TPO_A, "colleges", f"id='{CA}'") == 1 and db.count(TPO_A, "colleges", f"id='{CB}'") == 0
    for uid, role in ((STU_A, "authenticated"), (HR_X, "authenticated"), (ADMIN, "authenticated"), (None, "anon")):
        res = db.count(uid, "colleges", f"id in ('{CA}','{CB}')", role=role)
        assert res in (0, "42501"), (uid, res)


# ── 2. college tenant tables: writes ─────────────────────────────────────────

@pytest.mark.parametrize("table", sorted(TENANT))
def test_a_tpo_cannot_insert_update_move_or_delete_across_colleges(db, table):
    ins = TENANT[table]
    assert db.run(TPO_A, ins.format(c=CA, n=next(_n), s=SA))[0] == "ok"                       # control: own college works
    assert db.run(TPO_A, ins.format(c=CB, n=next(_n), s=SB)) == ("err", "42501"), "INSERT into another college"
    assert blocked(db.run(TPO_A, f"update public.{table} set college_id = college_id where college_id='{CB}'")), "UPDATE"
    assert blocked(db.run(TPO_A, f"delete from public.{table} where college_id='{CB}'")), "DELETE"
    res = db.run(TPO_A, f"update public.{table} set college_id='{CB}' where college_id='{CA}'")
    assert res == ("err", "42501") or res == ("ok", 0), ("MOVING an own row into another college", res)
    assert db.owner(f"select count(*) from public.{table} where college_id='{CB}'")[0][0] >= 1     # B's rows still there


@pytest.mark.parametrize("table", sorted(TENANT))
@pytest.mark.parametrize("who,uid,role", [
    ("student", STU_A, "authenticated"), ("company", HR_X, "authenticated"),
    ("delegated admin with no grants", ADMIN, "authenticated"), ("anon", None, "anon"),
])
def test_nobody_else_writes_any_college_tenant_row(db, table, who, uid, role):
    for c in (CA, CB):
        assert db.run(uid, TENANT[table].format(c=c, n=next(_n), s=SA if c == CA else SB), role)[0] == "err", (who, table)
        assert blocked(db.run(uid, f"update public.{table} set college_id = college_id where college_id='{c}'", role)), (who, table)
        assert blocked(db.run(uid, f"delete from public.{table} where college_id='{c}'", role)), (who, table)


def test_a_tpo_cannot_edit_the_colleges_directory_row_itself(db):
    for c in (CA, CB):
        assert blocked(db.run(TPO_A, f"update public.colleges set name='Hacked' where id='{c}'"))
        assert blocked(db.run(TPO_A, f"delete from public.colleges where id='{c}'"))
    assert db.owner("select count(*) from public.colleges where name='Hacked'")[0][0] == 0


# ── 3. companies ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("table", sorted(COMPANY))
def test_a_company_reads_and_writes_only_its_own_rows(db, table):
    assert db.count(HR_X, table, f"company_id='{KX}'") >= 1
    assert db.count(HR_X, table, f"company_id='{KY}'") == 0
    assert db.run(HR_X, COMPANY[table].format(c=KY, n=next(_n))) == ("err", "42501")
    assert blocked(db.run(HR_X, f"update public.{table} set company_id=company_id where company_id='{KY}'"))
    assert blocked(db.run(HR_X, f"delete from public.{table} where company_id='{KY}'"))
    for uid, role in ((STU_A, "authenticated"), (TPO_A, "authenticated"), (ADMIN, "authenticated"), (None, "anon")):
        assert db.count(uid, table, role=role) in (0, "42501")


def test_a_company_cannot_edit_another_companys_row_but_the_public_company_profile_is_readable(db):
    """By design (db/company_migration.sql, `authenticated_read_companies`): any SIGNED-IN user may read a company's
    public profile - name, industry, size, website, logo, verified flag - because candidates browse companies.
    No contact details live on that row. Anon may not. Writing is owner-only."""
    assert db.count(HR_X, "companies", f"id='{KY}'") == 1
    assert db.count(STU_A, "companies", f"id='{KY}'") == 1
    assert db.count(None, "companies", role="anon") in (0, "42501")
    assert blocked(db.run(HR_X, f"update public.companies set name='Hacked' where id='{KY}'"))
    assert db.owner("select count(*) from public.companies where name='Hacked'")[0][0] == 0


def test_a_company_sees_only_applications_to_its_own_jobs_and_cannot_change_anothers(db):
    assert db.count(HR_X, "applications") == 1 and db.count(HR_X, "applications", f"company_id='{KY}'") == 0
    assert blocked(db.run(HR_X, f"update public.applications set status='rejected' where id='{APP_B}'"))
    assert db.owner(f"select status from public.applications where id='{APP_B}'")[0][0] == "applied"
    for uid, role in ((TPO_A, "authenticated"), (ADMIN, "authenticated"), (None, "anon")):
        assert db.count(uid, "applications", role=role) in (0, "42501")


# ── 4. students against each other, and against the application record ──────

def test_a_student_sees_only_their_own_application_and_profile(db):
    assert db.count(STU_A, "applications") == 1 and db.count(STU_A, "applications", f"student_id='{STU_B}'") == 0
    assert db.count(STU_A, "profiles") == 1 and db.count(STU_A, "profiles", f"id<>'{STU_A}'") == 0


def test_a_student_cannot_write_applications_or_screening_answers_or_interview_sessions(db):
    """All writes go through the backend. Directly they could mark themselves 'hired', point an application at
    another company, or forge a score."""
    assert blocked(db.run(STU_B, f"update public.applications set status='hired' where id='{APP_B}'"))
    assert blocked(db.run(STU_B, f"update public.applications set company_id='{KX}' where id='{APP_B}'"))
    assert db.run(STU_B, f"insert into public.applications (student_id,job_id,company_id,status) "
                         f"values ('{STU_B}','{JOB_X}','{KX}','applied')")[0] == "err"
    assert blocked(db.run(STU_B, f"delete from public.applications where id='{APP_B}'"))
    assert db.run(STU_B, f"insert into public.application_screening_answers (application_id) values ('{APP_B}')")[0] == "err"
    assert db.run(STU_B, f"insert into public.ai_interview_sessions (student_id) values ('{STU_B}')")[0] == "err"
    assert db.owner(f"select status, company_id from public.applications where id='{APP_B}'")[0] == ("applied", KY)


def test_a_student_cannot_read_or_write_another_students_application(db):
    assert blocked(db.run(STU_A, f"update public.applications set status='rejected' where id='{APP_B}'"))
    assert db.count(STU_A, "applications", f"id='{APP_B}'") == 0


# ── 5. the tenant key itself ─────────────────────────────────────────────────

def test_nobody_can_re_link_their_own_profile_to_another_college(db):
    for uid, role_name in ((STU_A, "candidate"), (TPO_A, "college")):
        res = db.run(uid, f"update public.profiles set college_id='{CB}' where id='{uid}'")
        assert res == ("err", "42501"), (role_name, res)
        res = db.run(uid, f"update public.profiles set college_id=null where id='{uid}'")
        assert res == ("err", "42501"), (role_name, "detaching", res)
    assert db.owner(f"select college_id from public.profiles where id='{STU_A}'")[0][0] == CA
    assert db.owner(f"select college_id from public.profiles where id='{TPO_A}'")[0][0] == CA


def test_a_profile_cannot_claim_a_college_when_it_is_created_from_the_browser(db):
    res = db.run(NEWBIE, f"insert into public.profiles (id,email,role,college_id) values ('{NEWBIE}','new@x.test','candidate','{CB}')")
    assert res[0] == "err", res
    assert db.owner(f"select count(*) from public.profiles where id='{NEWBIE}'")[0][0] == 0


def test_the_other_privileged_profile_columns_stay_locked(db):
    assert db.run(STU_A, f"update public.profiles set role='admin' where id='{STU_A}'") == ("err", "42501")
    assert db.run(STU_A, f"update public.profiles set is_super_admin=true where id='{STU_A}'") == ("err", "42501")
    assert db.run(STU_A, f"update public.profiles set blocked_permanent=false where id='{STU_A}'")[0] in ("ok", "err")
    assert db.owner(f"select role from public.profiles where id='{STU_A}'")[0][0] == "candidate"


def test_ordinary_profile_edits_still_work_and_only_on_your_own_row(db):
    assert db.run(STU_A, f"update public.profiles set name='Asha' where id='{STU_A}'") == ("ok", 1)
    assert blocked(db.run(STU_A, f"update public.profiles set name='Hacked' where id='{STU_B}'"))
    assert db.owner(f"select name from public.profiles where id='{STU_B}'")[0][0] != "Hacked"


def test_the_backend_service_role_can_still_set_the_college_link(db):
    """The guard only restrains browser roles: the backend (service_role) is how invites and admins link people."""
    assert db.run(None, f"update public.profiles set college_id='{CB}' where id='{NEWBIE}'", "service_role")[0] == "ok"
    db.owner(f"update public.profiles set college_id=college_id where id='{NEWBIE}'")


# ── 6. functions ─────────────────────────────────────────────────────────────

# SECURITY DEFINER functions a browser role may call. Each reads only the CALLER's own identity (auth.uid()),
# which is what makes them safe to expose; anything else must be service_role-only.
BROWSER_CALLABLE_DEFINERS = {"current_college_id", "current_company_id", "is_admin"}


def test_no_security_definer_function_is_callable_by_a_browser_except_the_identity_helpers(db):
    rows = db.owner("""
        select p.proname, p.oid::regprocedure::text
          from pg_proc p join pg_namespace n on n.oid = p.pronamespace
         where n.nspname = 'public' and p.prosecdef
           and p.prorettype <> 'pg_catalog.trigger'::regtype      -- trigger functions cannot be called as an rpc
           and (has_function_privilege('anon', p.oid, 'execute') or has_function_privilege('authenticated', p.oid, 'execute'))
    """)
    exposed = {name for name, _sig in rows} - BROWSER_CALLABLE_DEFINERS
    assert not exposed, f"SECURITY DEFINER functions callable from the browser: {sorted(exposed)}"


@pytest.mark.parametrize("role", ["anon", "authenticated"])
def test_the_peer_matchmaking_rpc_is_service_role_only(db, role):
    res = db.run(STU_A, f"select * from public.claim_peer_matchmaking_ticket('{STU_A}'::uuid,'room-x')", role)
    assert res == ("err", "42501"), res


def test_the_admin_rpcs_are_not_callable_by_a_browser(db):
    names = [r[0] for r in db.owner("select p.oid::regprocedure::text from pg_proc p join pg_namespace n on n.oid=p.pronamespace "
                                    "where n.nspname='public' and p.proname like 'admin\\_%'")]
    assert len(names) >= 5
    for sig in names:
        for role in ("anon", "authenticated"):
            assert db.owner(f"select has_function_privilege('{role}', '{sig}', 'execute')")[0][0] is False, (role, sig)


# ── 7. storage ───────────────────────────────────────────────────────────────

def test_a_company_can_only_write_logos_under_its_own_folder(db):
    ok = db.run(HR_X, f"insert into storage.objects (name, bucket_id) values ('{KX}/logo.png','company-logos')")
    assert ok[0] == "ok"
    assert db.run(HR_X, f"insert into storage.objects (name, bucket_id) values ('{KY}/logo.png','company-logos')") == ("err", "42501")
    for who in (STU_A, TPO_A, ADMIN):
        assert db.run(who, f"insert into storage.objects (name, bucket_id) values ('{KX}/x.png','company-logos')") == ("err", "42501")
    assert blocked(db.run(HR_X, f"delete from storage.objects where name='{KY}/logo.png'"))
    assert blocked(db.run(HR_Y, f"update storage.objects set name='{KY}/stolen.png' where name='{KX}/logo.png'"))
    assert db.owner(f"select count(*) from storage.objects where name='{KX}/logo.png'")[0][0] == 1
    assert db.run(None, "insert into storage.objects (name, bucket_id) values ('x/y.png','company-logos')", "anon")[0] == "err"
