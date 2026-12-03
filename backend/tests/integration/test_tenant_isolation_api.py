"""Tenant isolation: no user may read or write another college's (or company's) data.

The companion of docs/security/tenant-isolation-audit.md. Everything here goes through the real FastAPI
app, routers and auth dependencies; only Supabase is replaced by the in-memory fakes. The fakes do NOT
evaluate row-level security, so these tests prove the APPLICATION layer. The RLS policies are proved
separately against a real PostgreSQL in tests/integration/test_tenant_isolation_sql.py.

The sweeps are generated from the live OpenAPI schema, so a route added tomorrow is covered (or the sweep
fails loudly on a path parameter it does not know how to fill).
"""
import re
from types import SimpleNamespace

import pytest

from oa_support import oa  # noqa: F401  (fixture, used by name)
from app.main import app
from app.services.college import membership

ZERO = "00000000-0000-0000-0000-000000000000"
METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE")


def routes(*prefixes):
    """Every (METHOD, openapi path) under the prefixes, from the live app."""
    out = []
    for path, ops in app.openapi()["paths"].items():
        if path.startswith(prefixes):
            out += [(m.upper(), path) for m in ops if m.upper() in METHODS]
    return out


def fill(path, **ids):
    """Concrete URL: known params from `ids`, anything else a zero UUID."""
    return re.sub(r"\{([^}]+)\}", lambda m: ids.get(m.group(1), ZERO), path)


# One body that satisfies every college write route's validation, so a 404 means "not yours" and not "bad body".
BODY = {"name": "X", "email": "x@x.edu", "branch": "CSE", "graduationYear": 2026, "companyName": "X", "role": "R",
        "date": "2031-01-01", "eligibility": {}, "status": "Active", "duration": "24h", "reason": "x",
        "placementStatus": "placed", "code": "X", "studentIds": []}


_SPEC = app.openapi()


_KEY_VALUES = {"status": "shortlisted", "round_type": "tech", "mode": "ai"}


def _sample(schema, key=""):
    """A minimal valid value for an OpenAPI schema (so a 404 means 'not yours', never 'bad body')."""
    if "$ref" in schema:
        schema = _SPEC["components"]["schemas"][schema["$ref"].rsplit("/", 1)[1]]
    for k in ("anyOf", "oneOf"):
        if k in schema:
            return _sample(next((x for x in schema[k] if x.get("type") != "null"), schema[k][0]), key)
    if "allOf" in schema:
        return _sample(schema["allOf"][0], key)
    if key in _KEY_VALUES:                                   # fields whose validators a schema cannot express
        return _KEY_VALUES[key]
    if "enum" in schema:
        return schema["enum"][0]
    t, fmt = schema.get("type"), schema.get("format")
    if t == "object" or "properties" in schema:
        req = schema.get("required", [])
        return {k: _sample(v, k) for k, v in schema.get("properties", {}).items() if k in req}
    if t == "array":
        return []
    if t == "boolean":
        return False
    if t in ("integer", "number"):
        return max(schema.get("minimum", 1), 1)
    if fmt == "uuid":
        return ZERO
    if fmt == "date":
        return "2031-01-01"
    if fmt == "date-time":
        return "2031-01-01T00:00:00+00:00"
    return "x"


def request_args(method, openapi_path):
    """json body + required query params for a route, derived from the live OpenAPI schema."""
    op = _SPEC["paths"][openapi_path][method.lower()]
    kw = {}
    body = (op.get("requestBody", {}).get("content", {}).get("application/json", {}) or {}).get("schema")
    if body is not None:
        kw["json"] = _sample(body)
    q = {p["name"]: _sample(p.get("schema", {}), p["name"]) for p in op.get("parameters", [])
         if p["in"] == "query" and p.get("required")}
    if q:
        kw["params"] = q
    return kw


def call(env, method, path, headers=None, **kw):
    if method in ("POST", "PUT", "PATCH") and "json" not in kw and "files" not in kw:
        kw["json"] = dict(BODY)
    return env.client.request(method, path, headers=headers or {}, **kw)


def call_route(env, method, openapi_path, headers, **ids):
    """Call a route with the ids given and a schema-valid body / required query."""
    return env.client.request(method, fill(openapi_path, **ids), headers=headers, **request_args(method, openapi_path))


COLLEGE_ROUTES = routes("/api/students", "/api/drives", "/api/departments", "/api/shortlist", "/api/dashboard")
COMPANY_ROUTES = routes("/company")
ADMIN_ROUTES = routes("/admin")
# PeerMeet (/candidate/peer-*) is the one place under /candidate that takes ANY signed-in user (get_current_user,
# not require_candidate_role). Every row it touches is keyed by the caller's own id, so it is not a cross-tenant
# read, but a non-student can enter the matchmaking pool: audit finding F-13, reported not fixed.
CANDIDATE_ROUTES = [(m, p) for m, p in routes("/candidate") if not p.startswith("/candidate/peer-")]
PEER_ROUTES = [(m, p) for m, p in routes("/candidate") if p.startswith("/candidate/peer-")]

# Admin routes that are deliberately open to ANY signed-in admin (no grant needed), with the reason each is safe:
#  /admin/me, /admin/permissions/catalog  - the caller's own grants / the static list of permission names
#  /admin/admin-users/{id}/permissions    - self, or Super Admin only (checked in the handler; tested below)
#  /admin/overview, /admin/search         - documented in the routers; asserted below to leak no tenant rows
ANY_ADMIN = {
    ("GET", "/admin/me"), ("GET", "/admin/permissions/catalog"),
    ("GET", "/admin/admin-users/{user_id}/permissions"),
    ("GET", "/admin/overview"), ("GET", "/admin/search"),
}


# ── fixtures ─────────────────────────────────────────────────────────

@pytest.fixture
def world(env):
    """Two colleges, each with a TPO, a student account, a roster row, a department and a drive."""
    env.college("col-1", "Alpha College")
    env.college("col-2", "Beta College")
    w = SimpleNamespace(env=env)
    w.tpo_a = env.user("tpo-a", "college", profile={"college_id": "col-1"})
    w.tpo_b = env.user("tpo-b", "college", profile={"college_id": "col-2"})
    w.cand_a = env.user("cand-a", "candidate", email="asha@a.edu", profile={"college_id": "col-1", "college_name": "Alpha College"})
    w.cand_b = env.user("cand-b", "candidate", email="bela@b.edu", profile={"college_id": "col-2", "college_name": "Beta College"})
    env.db.add("students", id="stu-a", college_id="col-1", name="Asha A", email="asha@a.edu", branch="CSE",
               graduation_year=2026, employability_score=90, verification_status="verified",
               placement_status="not_placed", status="active")
    env.db.add("students", id="stu-b", college_id="col-2", name="Bela B", email="bela@b.edu", branch="IT",
               graduation_year=2027, employability_score=40, verification_status="pending",
               placement_status="placed", status="active")
    env.db.add("company_drives", id="drv-a", college_id="col-1", company_name="Acme", role="SDE",
               eligibility={}, drive_date="2030-01-01", status="Active")
    env.db.add("company_drives", id="drv-b", college_id="col-2", company_name="Globex", role="QA",
               eligibility={}, drive_date="2030-02-01", status="Draft")
    env.db.add("departments", id="dep-a", college_id="col-1", name="Computer Science", code="CSE")
    env.db.add("departments", id="dep-b", college_id="col-2", name="Information Technology", code="IT")
    return w


def snapshot(env, *tables):
    return {t: [dict(r) for r in env.db.rows(t)] for t in tables}


TENANT_TABLES = ("students", "company_drives", "departments", "college_contacts", "college_consents",
                 "college_platform_intent", "score_verifications")


# ═════════════════════════ 1. TPO A against college B ═════════════════════════

FOREIGN = {"student_id": "stu-b", "drive_id": "drv-b", "department_id": "dep-b"}
OWN = {"student_id": "stu-a", "drive_id": "drv-a", "department_id": "dep-a"}
ID_ROUTES = [(m, p) for m, p in COLLEGE_ROUTES if "{" in p]


def test_the_sweep_sees_the_whole_college_api():
    assert len(COLLEGE_ROUTES) >= 28 and len(ID_ROUTES) >= 12
    assert {m for m, _ in ID_ROUTES} >= {"GET", "PUT", "POST", "DELETE"}
    for _, p in ID_ROUTES:                                   # every path parameter is one we know how to fill
        assert set(re.findall(r"\{([^}]+)\}", p)) <= set(FOREIGN), p


@pytest.mark.parametrize("method,path", ID_ROUTES)
def test_tpo_a_gets_404_for_every_id_route_aimed_at_college_b(world, method, path):
    """GET / PUT / POST (block, restrict, unblock, ...) / DELETE with college B's id in the URL: 404, and
    nothing changes. The control call with A's own id must NOT be a 404, so this can't pass vacuously."""
    env = world.env
    before = snapshot(env, *TENANT_TABLES)
    r = call(env, method, fill(path, **FOREIGN), world.tpo_a)
    assert r.status_code == 404, (method, path, r.status_code, r.text[:200])
    assert snapshot(env, *TENANT_TABLES) == before
    control = call(env, method, fill(path, **OWN), world.tpo_a)
    assert control.status_code != 404, (method, path, "own-id control returned 404", control.text[:200])


@pytest.mark.parametrize("method,path", [(m, p) for m, p in COLLEGE_ROUTES if "{" not in p])
def test_tpo_a_never_receives_college_b_rows_from_a_list_or_report_route(world, method, path):
    """Every route without an id returns A's data only, whatever college id the client smuggles in the
    query string or the body."""
    env = world.env
    smuggled = {"college_id": "col-2", "collegeId": "col-2", "studentIds": ["stu-b"], "student_ids": ["stu-b"]}
    before = snapshot(env, *TENANT_TABLES)
    if method == "GET":
        r = call(env, method, path, world.tpo_a, params=smuggled)
    elif path.endswith("/upload"):
        import io
        csv = "name,email,branch,graduationYear\nZed,zed@x.edu,CSE,2026\n"
        r = env.client.post(path, headers=world.tpo_a, params=smuggled,
                            files={"file": ("r.csv", io.BytesIO(csv.encode()), "text/csv")})
    else:
        r = call(env, method, path, world.tpo_a, params=smuggled, json={**smuggled, "name": "X", "email": "x@x.edu",
                 "branch": "CSE", "graduationYear": 2026, "companyName": "X", "role": "R", "date": "2031-01-01",
                 "eligibility": {}, "status": "Active", "placementStatus": "placed"})
    assert r.status_code < 500, (method, path, r.status_code, r.text[:200])
    assert "bela@b.edu" not in r.text and "Bela B" not in r.text and "Globex" not in r.text \
        and "Information Technology" not in r.text, (method, path)
    # nothing of B's was touched, whatever A's call did to A's own rows
    after = snapshot(env, *TENANT_TABLES)
    for table in TENANT_TABLES:
        b_before = [r for r in before[table] if r.get("college_id") == "col-2"]
        b_after = [r for r in after[table] if r.get("college_id") == "col-2"]
        assert b_after == b_before, (method, path, table)


def test_tpo_a_cannot_create_or_move_a_record_into_college_b(world):
    env, a = world.env, world.tpo_a
    wanted = {"college_id": "col-2", "collegeId": "col-2"}
    st = env.client.post("/api/students/", headers=a, json={"name": "Zed", "email": "zed@a.edu", "branch": "CSE",
                         "graduationYear": 2026, **wanted})
    assert st.status_code == 201 and env.db.one("students", email="zed@a.edu")["college_id"] == "col-1"
    dr = env.client.post("/api/drives/", headers=a, json={"companyName": "Initech", "role": "SDE", "eligibility": {},
                         "date": "2031-01-01", "status": "Active", **wanted})
    assert dr.status_code in (200, 201) and env.db.one("company_drives", company_name="Initech")["college_id"] == "col-1"
    dp = env.client.post("/api/departments/", headers=a, json={"name": "Maths", "code": "MTH", **wanted})
    assert dp.status_code in (200, 201) and env.db.one("departments", name="Maths")["college_id"] == "col-1"
    # moving one of A's own rows into B through an update body
    assert env.client.put("/api/students/stu-a", headers=a, json={"name": "Asha A", **wanted}).status_code == 200
    assert env.client.put("/api/drives/drv-a", headers=a, json={"companyName": "Acme", **wanted}).status_code == 200
    assert env.client.put("/api/departments/dep-a", headers=a, json={"name": "Computer Science", **wanted}).status_code == 200
    for table, rid in (("students", "stu-a"), ("company_drives", "drv-a"), ("departments", "dep-a")):
        assert env.db.one(table, id=rid)["college_id"] == "col-1", table
    assert not [r for t in ("students", "company_drives", "departments") for r in env.db.rows(t)
                if r.get("college_id") == "col-2" and r["id"] not in ("stu-b", "drv-b", "dep-b")]


def test_a_csv_upload_by_college_a_lands_only_in_college_a(world):
    import io
    env = world.env
    csv = "name,email,branch,graduationYear,college_id\nZed,zed@a.edu,CSE,2026,col-2\nYui,yui@a.edu,IT,2026,col-2\n"
    r = env.client.post("/api/students/upload", headers=world.tpo_a,
                        files={"file": ("r.csv", io.BytesIO(csv.encode()), "text/csv")})
    assert r.status_code < 300, r.text
    assert {s["college_id"] for s in env.db.rows("students") if s["email"] in ("zed@a.edu", "yui@a.edu")} == {"col-1"}


def test_bulk_status_and_invites_by_college_a_ignore_college_b_ids(world):
    env = world.env
    r = env.client.put("/api/students/bulk-placement-status", headers=world.tpo_a,
                       json={"studentIds": ["stu-b", "stu-a"], "placementStatus": "placed"})
    assert r.json()["updatedCount"] == 1
    assert env.db.one("students", id="stu-b")["placement_status"] == "placed"        # unchanged (was already placed)
    env.db.one("students", id="stu-b").update(placement_status="not_placed")
    env.client.put("/api/students/bulk-placement-status", headers=world.tpo_a,
                   json={"studentIds": ["stu-b"], "placementStatus": "placed"})
    assert env.db.one("students", id="stu-b")["placement_status"] == "not_placed"
    inv = env.client.post("/api/students/onboard", headers=world.tpo_a, json={"studentIds": ["stu-b"]}).json()
    assert inv["considered"] == 0 and inv["invited"] == 0


def test_onboarding_and_platform_views_are_per_college(world):
    env = world.env
    mine = env.client.get("/api/dashboard/platform", headers=world.tpo_b)
    assert mine.status_code == 200
    assert "Alpha" not in mine.text and "asha@a.edu" not in mine.text
    r = env.client.put("/api/dashboard/onboarding", headers=world.tpo_a, json={"collegeId": "col-2", "college_id": "col-2"})
    assert r.status_code < 500
    assert not [x for t in ("college_contacts", "college_consents", "college_platform_intent")
                for x in env.db.rows(t) if x.get("college_id") == "col-2"]


# ═════════════════════════ 2. role boundaries ═════════════════════════

def _statuses(env, headers, rts):
    return {(m, p): call(env, m, fill(p), headers).status_code for m, p in rts}


def test_the_company_candidate_and_admin_sweeps_are_not_empty():
    assert len(COMPANY_ROUTES) >= 40 and len(CANDIDATE_ROUTES) >= 15 and len(ADMIN_ROUTES) >= 40 and len(PEER_ROUTES) >= 20


@pytest.mark.parametrize("role", ["candidate", "company"])
def test_candidates_and_companies_cannot_call_college_routes(world, role):
    h = world.env.user(f"x-{role}", role)
    bad = {k: v for k, v in _statuses(world.env, h, COLLEGE_ROUTES).items() if v != 403}
    assert not bad, bad


def test_a_tpo_cannot_call_company_candidate_or_admin_routes(world):
    env = world.env
    for name, rts in (("company", COMPANY_ROUTES), ("candidate", CANDIDATE_ROUTES), ("admin", ADMIN_ROUTES)):
        bad = {k: v for k, v in _statuses(env, world.tpo_a, rts).items() if v != 403}
        assert not bad, (name, bad)


def test_a_company_cannot_call_candidate_or_admin_routes_and_a_candidate_cannot_call_company_or_admin(world):
    env = world.env
    co, _ = env.company_user("hr-1")
    for h, rts in ((co, CANDIDATE_ROUTES + ADMIN_ROUTES), (world.cand_a, COMPANY_ROUTES + ADMIN_ROUTES)):
        bad = {k: v for k, v in _statuses(env, h, rts).items() if v != 403}
        assert not bad, bad


def test_the_role_in_editable_token_metadata_never_grants_a_route(world):
    env = world.env
    h = env.user("liar", "candidate", meta={"role": "admin"})
    bad = {k: v for k, v in _statuses(env, h, ADMIN_ROUTES + COLLEGE_ROUTES + COMPANY_ROUTES).items() if v != 403}
    assert not bad, bad


# ═════════════════════════ 3. admin permissions ═════════════════════════

GATED_ADMIN_ROUTES = [(m, p) for m, p in ADMIN_ROUTES if (m, p) not in ANY_ADMIN]


def test_the_admin_sweep_excludes_only_the_documented_any_admin_routes():
    assert len(GATED_ADMIN_ROUTES) == len(ADMIN_ROUTES) - len(ANY_ADMIN)
    assert ANY_ADMIN <= set(ADMIN_ROUTES)


@pytest.mark.parametrize("method,path", GATED_ADMIN_ROUTES)
def test_an_admin_with_no_grants_is_refused_on_every_gated_admin_route(env, method, path):
    h = env.user("adm-none", "admin", profile={"is_super_admin": False})
    r = call(env, method, fill(path), h)
    assert r.status_code == 403, (method, path, r.status_code, r.text[:200])


@pytest.mark.parametrize("method,path", GATED_ADMIN_ROUTES)
def test_no_token_is_unauthorised_on_every_admin_route(env, method, path):
    assert call(env, method, fill(path)).status_code == 401


def test_a_grant_for_one_permission_does_not_open_the_others(env):
    env.db.tables.setdefault("admin_user_permissions", [])
    h = env.user("adm-view", "admin", profile={"is_super_admin": False})
    env.db.add("admin_user_permissions", user_id="adm-view", permission="colleges.view", scope_type="global", scope_id=None)
    for method, path in GATED_ADMIN_ROUTES:
        if (method, path) == ("GET", "/admin/colleges"):
            continue
        # permissions are exact: colleges.view does not grant colleges.export / suspend / create / anything else
        r = call(env, method, fill(path), h)
        if path == "/admin/colleges/{college_id}" and method == "GET":
            continue
        assert r.status_code == 403, (method, path, r.status_code)


def test_a_college_scoped_grant_cannot_reach_another_college(env):
    env.db.tables.setdefault("admin_user_permissions", [])
    env.college("col-1", "Alpha College")
    env.college("col-2", "Beta College")
    h = env.user("adm-scoped", "admin", profile={"is_super_admin": False})
    env.db.add("admin_user_permissions", user_id="adm-scoped", permission="colleges.view",
               scope_type="college", scope_id="col-1")
    env.db.add("admin_user_permissions", user_id="adm-scoped", permission="colleges.suspend",
               scope_type="college", scope_id="col-1")
    assert env.client.get("/admin/colleges/col-2", headers=h).status_code == 403
    assert env.client.post("/admin/colleges/col-2/suspend", headers=h, json={"reason": "x"}).status_code == 403
    assert env.client.post("/admin/colleges/col-2/reactivate", headers=h, json={}).status_code == 403
    assert env.client.get("/admin/colleges/col-1", headers=h).status_code != 403


def test_super_admin_only_routes_refuse_a_delegated_admin_even_with_every_permission(env):
    from app.services.admin.permissions import ALL_PERMISSIONS
    env.db.tables.setdefault("admin_user_permissions", [])
    h = env.user("adm-all", "admin", profile={"is_super_admin": False})
    for perm in ALL_PERMISSIONS:
        env.db.add("admin_user_permissions", user_id="adm-all", permission=perm, scope_type="global", scope_id=None)
    assert env.client.get("/admin/admin-users/someone-else/permissions", headers=h).status_code == 403
    for m, p in routes("/admin/admin-users"):
        if (m, p) in ANY_ADMIN:
            continue
        assert call(env, m, fill(p), h).status_code == 403, (m, p)


def test_the_any_admin_routes_show_a_grantless_admin_nothing_of_any_college(world):
    env = world.env
    h = env.user("adm-none", "admin", profile={"is_super_admin": False})
    for q in ("Asha", "Alpha", "bela@b.edu", "Globex"):
        r = env.client.get("/admin/search", headers=h, params={"q": q})
        assert r.status_code == 200 and r.json()["groups"] == {}, (q, r.text[:200])
    ov = env.client.get("/admin/overview", headers=h)
    for leak in ("asha@a.edu", "bela@b.edu", "Alpha College", "Beta College"):
        assert leak not in ov.text


# ═════════════════════════ 4. changing your own college (F-01, F-06) ═════════════════════════

def patch_profile(env, headers, **body):
    return env.client.patch("/auth/profile", headers=headers, json=body)


def test_a_tpo_cannot_move_their_own_account_to_another_college_by_naming_it(world):
    env = world.env
    r = patch_profile(env, world.tpo_a, collegeName="Beta College")
    assert r.status_code == 200
    assert env.db.one("profiles", id="tpo-a")["college_id"] == "col-1"
    assert [s["email"] for s in env.client.get("/api/students/", headers=world.tpo_a).json()] == ["asha@a.edu"]
    assert env.client.get("/api/students/stu-b", headers=world.tpo_a).status_code == 404


def test_a_tpo_cannot_set_college_id_directly_either(world):
    env = world.env
    patch_profile(env, world.tpo_a, collegeId="col-2", college_id="col-2")
    assert env.db.one("profiles", id="tpo-a")["college_id"] == "col-1"


def test_a_candidate_of_a_managed_college_cannot_switch_college(world):
    env = world.env
    r = patch_profile(env, world.cand_a, collegeName="Beta College")
    assert r.status_code == 200
    assert env.db.one("profiles", id="cand-a")["college_id"] == "col-1"      # tenant key untouched
    assert env.db.one("profiles", id="cand-a")["college_name"] == "Beta College"  # the typed text is still just text


def test_a_candidate_cannot_join_a_managed_college_they_are_not_on_the_roster_of(world):
    env = world.env
    h = env.user("cand-new", "candidate", email="stranger@x.com")
    patch_profile(env, h, collegeName="Beta College")
    assert env.db.one("profiles", id="cand-new").get("college_id") in (None, "")
    patch_profile(env, h, collegeName="  beta college ")                      # case / spacing tricks
    assert env.db.one("profiles", id="cand-new").get("college_id") in (None, "")


def test_a_candidate_on_the_roster_links_to_that_college_when_they_name_it(world):
    env = world.env
    h = env.user("cand-roster", "candidate", email="Bela@B.edu")             # roster holds bela@b.edu
    patch_profile(env, h, collegeName="Beta College")
    assert env.db.one("profiles", id="cand-roster")["college_id"] == "col-2"


def test_a_college_nobody_manages_can_still_be_picked_by_name(world):
    env = world.env
    h = env.user("cand-solo", "candidate", email="solo@x.com")
    patch_profile(env, h, collegeName="Some Unmanaged Institute")
    cid = env.db.one("profiles", id="cand-solo")["college_id"]
    assert cid and env.db.one("colleges", id=cid)["name"] == "Some Unmanaged Institute"
    assert not membership.college_is_managed(cid)


def test_a_company_account_cannot_be_given_a_college_by_name(world):
    env = world.env
    h, _ = env.company_user("hr-9")
    patch_profile(env, h, collegeName="Alpha College")
    assert env.db.one("profiles", id="hr-9").get("college_id") in (None, "")


def test_a_forged_invite_college_id_in_token_metadata_is_not_believed(world):
    """user_metadata is editable by the account holder, so `collegeId` there only counts when the college's
    roster really holds that email."""
    env = world.env
    token = env.auth.add_user("forger", "forger@x.com", "Passw0rd!x", {"role": "candidate", "collegeId": "col-2"})
    r = env.client.get("/auth/profile", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200
    assert env.db.one("profiles", id="forger").get("college_id") in (None, "")


def test_a_genuine_invite_college_id_is_believed_when_the_email_is_on_the_roster(world):
    env = world.env
    token = env.auth.add_user("invited", "bela@b.edu", "Passw0rd!x", {"role": "candidate", "collegeId": "col-2"})
    r = env.client.get("/auth/profile", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200
    assert env.db.one("profiles", id="invited")["college_id"] == "col-2"


def test_a_college_role_in_token_metadata_never_creates_a_tpo_profile(world):
    env = world.env
    token = env.auth.add_user("fake-tpo", "fake@x.com", "Passw0rd!x", {"role": "college", "collegeId": "col-2"})
    r = env.client.get("/auth/profile", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 403
    assert not [p for p in env.db.rows("profiles") if p["id"] == "fake-tpo"]


# ═════════════════════════ 5. companies ═════════════════════════

def _job_for(env, company, jid, **extra):
    return env.db.add("jobs", id=jid, company_id=company["id"], title=f"Job {jid}", status="published", **extra)


@pytest.fixture
def firms(world):
    """Company X and company Y, each with a job; students from both colleges applied to X's job; one student
    applied only to Y's job."""
    env = world.env
    x_h, x = env.company_user("hr-x", "Xcorp")
    y_h, y = env.company_user("hr-y", "Ycorp")
    jx, jy = _job_for(env, x, "job-x"), _job_for(env, y, "job-y")
    # college accounts' candidates (profiles) and their applications
    app_xa = env.db.add("applications", id="app-xa", student_id="cand-a", job_id="job-x", company_id=x["id"],
                        status="applied", applied_at="2030-01-01T00:00:00+00:00")
    app_xb = env.db.add("applications", id="app-xb", student_id="cand-b", job_id="job-x", company_id=x["id"],
                        status="applied", applied_at="2030-01-01T00:00:00+00:00")
    env.db.add("profiles", id="loner", email="loner@x.com", role="candidate", name="Loner Nonapplicant",
               college_id="col-1")
    env.db.add("profiles", id="cand-y", email="yonly@x.com", role="candidate", name="Y Only", college_id="col-1")
    app_y = env.db.add("applications", id="app-y", student_id="cand-y", job_id="job-y", company_id=y["id"],
                       status="applied", applied_at="2030-01-01T00:00:00+00:00")
    drive_a = env.db.add("job_drives", id="dr-xa", job_id="job-x", college_id="col-1", status="live",
                         is_on_campus=True)
    env.db.add("job_drive_rounds", id="rnd-1", drive_id="dr-xa", round_number=1, round_type="tech", mode="ai")
    env.db.add("job_drives", id="dr-y", job_id="job-y", college_id="col-1", status="live", is_on_campus=True)
    return SimpleNamespace(x=x_h, y=y_h, cx=x, cy=y, jx=jx, jy=jy, app_xa=app_xa, app_xb=app_xb, app_y=app_y,
                           drive_a=drive_a)


FOREIGN_CO = {"job_id": "job-y", "drive_id": "dr-y", "application_id": "app-y"}
OWN_CO = {"job_id": "job-x", "drive_id": "dr-xa", "application_id": "app-xa", "round_id": "rnd-1"}
JOB_ROUTES = [(m, p) for m, p in COMPANY_ROUTES if "{job_id}" in p]


def test_the_company_sweep_covers_the_job_family():
    assert len(JOB_ROUTES) >= 30


@pytest.mark.parametrize("method,path", JOB_ROUTES)
def test_company_x_gets_404_on_every_job_route_aimed_at_company_y(world, firms, method, path):
    env = world.env
    before = snapshot(env, "jobs", "applications", "job_drives", "job_drive_rounds", "application_round_results")
    r = call_route(env, method, path, firms.x, **FOREIGN_CO)
    assert r.status_code == 404, (method, path, r.status_code, r.text[:200])
    assert snapshot(env, "jobs", "applications", "job_drives", "job_drive_rounds", "application_round_results") == before


def test_company_x_cannot_reach_company_ys_application_through_its_own_job(world, firms):
    env = world.env
    assert env.client.get("/company/jobs/job-x/applicants/app-y", headers=firms.x).status_code == 404
    r = env.client.patch("/company/jobs/job-x/applicants/app-y/status", headers=firms.x, json={"status": "shortlisted"})
    assert r.status_code == 404
    assert env.db.one("applications", id="app-y")["status"] == "applied"


def test_company_x_sees_only_students_who_applied_to_its_jobs(world, firms):
    env = world.env
    listed = env.client.get("/company/jobs/job-x/applicants", headers=firms.x).json()
    assert {r["student_id"] for r in listed} == {"cand-a", "cand-b"}
    blob = " ".join(str(r) for r in listed)
    assert "loner@x.com" not in blob and "Loner" not in blob and "yonly@x.com" not in blob
    # ...and Y's list holds only Y's applicant
    assert {r["student_id"] for r in env.client.get("/company/jobs/job-y/applicants", headers=firms.y).json()} == {"cand-y"}


def test_a_drive_only_ever_lists_students_of_its_own_college(world, firms):
    """A job can have applicants from many colleges; a campus drive belongs to ONE."""
    env = world.env
    rows = env.client.get("/company/jobs/job-x/drives/dr-xa/rounds/rnd-1/applicants", headers=firms.x)
    assert rows.status_code == 200, rows.text
    ids = {r["student_id"] for r in rows.json()}
    assert ids == {"cand-a"}                                 # cand-b is college B's: not in college A's drive


def test_a_round_decision_cannot_be_made_for_a_student_of_a_different_college(world, firms):
    """F-08: the shortlist/reject route used to accept any application to the job, including one from a
    student of a college this drive does not belong to."""
    env = world.env
    base = "/company/jobs/job-x/drives/dr-xa/rounds/rnd-1/applicants"
    foreign = env.client.post(f"{base}/app-xb/status", headers=firms.x, json={"status": "shortlisted"})
    assert foreign.status_code == 404, foreign.text
    assert not env.db.rows("application_round_results")
    ok = env.client.post(f"{base}/app-xa/status", headers=firms.x, json={"status": "shortlisted"})
    assert ok.status_code == 200, ok.text
    assert [r["application_id"] for r in env.db.rows("application_round_results")] == ["app-xa"]


def test_company_y_cannot_decide_on_company_xs_round(world, firms):
    env = world.env
    r = env.client.post("/company/jobs/job-x/drives/dr-xa/rounds/rnd-1/applicants/app-xa/status",
                        headers=firms.y, json={"status": "rejected"})
    assert r.status_code == 404 and not env.db.rows("application_round_results")


def test_a_company_cannot_see_candidate_or_college_data_through_its_own_routes(world, firms):
    env = world.env
    r = env.client.get("/company/jobs/options/colleges", headers=firms.x)
    assert r.status_code == 200
    # the picker lists college NAMES to choose from, never a roster, a TPO or a student
    for leak in ("asha@a.edu", "bela@b.edu", "tpo-a", "tpo-b", "Asha A", "Bela B"):
        assert leak not in r.text


# ═════════════════════════ 6. candidates ═════════════════════════

def test_candidates_of_one_college_only_see_their_own_colleges_drives(world, firms):
    env = world.env
    env.db.one("job_drives", id="dr-xa").update(college_id="col-1")
    r_b = env.client.get("/candidate/jobs/job-x", headers=world.cand_b)
    assert r_b.status_code in (403, 404) or "dr-xa" not in r_b.text
    assert "dr-xa" not in env.client.get("/candidate/jobs", headers=world.cand_b).text


def test_a_candidate_cannot_read_another_candidates_application(world, firms):
    env = world.env
    for path in ("/candidate/jobs/applications/app-xa", "/candidate/jobs/applications/app-xa/rounds"):
        assert env.client.get(path, headers=world.cand_b).status_code in (403, 404), path


# ═════════════════════════ 7. onboarding-test (F-09) ═════════════════════════

def test_inviting_for_one_assessment_never_rewrites_another_assessments_invite(oa, monkeypatch):
    """F-09: the post-send `oa_invites` update was keyed by application only."""
    from oa_support import ASSESSMENT_URL, coding_assessment, seed_platform_problem
    from app.routers.company import assessment as co_oa

    seed_platform_problem(oa.db)
    assert oa.client.put(ASSESSMENT_URL, json=coding_assessment("two-sum")).status_code == 200
    monkeypatch.setattr(co_oa.oa_emails, "send_invite", lambda *a, **k: "sent")
    # an invite row for the same application under a DIFFERENT assessment (stale / other drive)
    other = oa.db.store.setdefault("oa_invites", [])
    other.append({"id": "inv-other", "application_id": "app-1", "assessment_id": "someone-elses-assessment",
                  "status": "invited", "email_status": "skipped", "last_emailed_at": None})
    r = oa.client.post(ASSESSMENT_URL + "/invites", json={"application_ids": ["app-1"]})
    assert r.status_code == 200, r.text
    row = next(i for i in oa.db.store["oa_invites"] if i["id"] == "inv-other")
    assert row["email_status"] == "skipped" and row["last_emailed_at"] is None
