"""Shared world for the OA authoring / pools / scoring tests.

In-memory Supabase (tests/oa_fake_db.py) and the REAL judge. Validation of
company code refuses anything but the Piston backend, so the judge is configured
as Piston and `oa_judge._run_piston` is pointed at the local runner here — the
production code path runs unchanged; only the sandbox behind it is stood in for.
"""
from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))   # tests/ (oa_fake_db)

from oa_fake_db import FakeDB  # noqa: E402

from app.deps import require_candidate_role, require_company_role  # noqa: E402
from app.main import app  # noqa: E402
from app.routers.candidate import assessment as cand_oa, assessment_code as cand_code  # noqa: E402
from app.routers.company import assessment as co_oa, oa_problems as co_problems  # noqa: E402
from app.services import llm_quota  # noqa: E402
from app.services.candidate import oa_judge  # noqa: E402

NOW = datetime.now(timezone.utc)
COLLEGE = "col-1"
COMPANIES = {"co-user-1": {"id": "co-1"}, "co-user-2": {"id": "co-2"}}
STUDENTS = {f"stu-{i}": {"id": f"stu-{i}", "college_id": COLLEGE, "domain": "tech"} for i in range(1, 41)}
START = {"agreed": True, "details": {"full_name": "Asha Verma", "phone": "+91 98765 43210", "college": "Alpha College",
                                     "roll_number": "2024101108", "branch": "CSE", "graduation_year": 2026, "cgpa": 8.7}}
ASSESSMENT_URL = "/company/jobs/job-1/drives/drive-1/assessment"

SUM_PY = "def sum_list(nums):\n    return sum(nums)\n"
SUM_JS = "function sumList(nums) { return nums.reduce((a, b) => a + b, 0); }"


def sum_tests(n_visible=2, n_hidden=7):
    """Distinct inputs for sumList(nums)."""
    cases = [[list(range(1, k + 2))] for k in range(n_visible + n_hidden)]
    return [{"args": a, "is_visible": i < n_visible} for i, a in enumerate(cases)]


def problem_body(**overrides):
    body = {
        "title": "Sum a list",
        "difficulty": "Easy",
        "topics": ["Arrays"],
        "statement_html": "<p>Return the sum of <code>nums</code>.</p><script>alert(1)</script>",
        "constraints_html": "<ul><li>1 &lt;= n &lt;= 100</li></ul>",
        "function_name": "sumList",
        "params": ["nums"],
        "compare": "exact",
        "reference_solutions": {"python": SUM_PY},
        "tests": sum_tests(),
    }
    body.update(overrides)
    return body


@pytest.fixture
def oa(monkeypatch):
    db = FakeDB()
    for m in (cand_oa, cand_code, co_oa, co_problems, llm_quota):
        monkeypatch.setattr(m, "db_client", db)
    monkeypatch.setenv("OA_JUDGE_BACKEND", "piston")
    monkeypatch.setenv("OA_PISTON_URL", "http://piston.test")
    monkeypatch.setenv("OA_ALLOW_LOCAL_JUDGE", "1")
    monkeypatch.setenv("OA_MAX_SUBMISSIONS_PER_QUESTION", "50")
    monkeypatch.delenv("OA_VALIDATE_DAILY_LIMIT", raising=False)

    calls = SimpleNamespace(piston=[], local_direct=0)

    def piston(language, prog, stdin, limits=None):           # the sandbox, stood in for by the local runner
        calls.piston.append({"language": language, "limits": limits, "stdin": stdin})
        return real_local(language, prog, stdin, limits)

    real_local = oa_judge._run_local

    def local_direct(*a, **k):                                 # anything calling the local judge directly
        calls.local_direct += 1
        return real_local(*a, **k)

    monkeypatch.setattr(oa_judge, "_run_piston", piston)
    monkeypatch.setattr(oa_judge, "_run_local", local_direct)
    monkeypatch.setattr(cand_code, "MIN_SECONDS_BETWEEN_RUNS", 0)
    monkeypatch.setattr(cand_oa, "_notify_submitted", lambda attempt: None)
    monkeypatch.setattr(cand_oa, "_trigger_rescore", lambda application_id: None)

    drive = {"id": "drive-1", "job_id": "job-1", "college_id": COLLEGE, "status": "live",
             "oa_window_start": (NOW - timedelta(hours=1)).isoformat(),
             "oa_window_end": (NOW + timedelta(hours=2)).isoformat()}
    db.store["applications"] = [
        {"id": f"app-{i}", "student_id": f"stu-{i}", "job_id": "job-1", "company_id": "co-1", "status": "applied",
         "applied_at": "2026-01-01"} for i in range(1, 41)
    ]
    monkeypatch.setattr(co_oa, "get_company_by_owner_id", lambda uid: COMPANIES.get(uid))
    monkeypatch.setattr(co_oa, "get_job", lambda jid: {"id": jid, "company_id": "co-1", "title": "Backend", "domain": "tech"})
    monkeypatch.setattr(co_oa, "list_drives_for_job", lambda jid: [drive])
    monkeypatch.setattr(co_oa, "list_applications_for_job", lambda jid: db.store["applications"])
    monkeypatch.setattr(co_oa, "get_profiles_basic", lambda ids: {i: {"id": i, "name": i} for i in ids})
    monkeypatch.setattr(co_oa, "get_profiles_college_map", lambda ids: {i: COLLEGE for i in ids})
    monkeypatch.setattr(cand_oa, "get_application",
                        lambda aid: next((a for a in db.store["applications"] if a["id"] == aid), None))
    monkeypatch.setattr(cand_oa, "get_job", lambda jid: {"id": jid, "title": "Backend", "domain": "tech"})
    monkeypatch.setattr(cand_oa, "get_drive_for_job_college", lambda jid, cid: drive if cid == COLLEGE else None)

    who = {"company": "co-user-1", "candidate": "stu-1"}
    app.dependency_overrides[require_company_role] = lambda: {"id": who["company"], "profile_role": "company"}
    app.dependency_overrides[require_candidate_role] = lambda: STUDENTS[who["candidate"]]

    world = SimpleNamespace(db=db, client=TestClient(app), who=who, calls=calls, drive=drive)
    world.as_company = lambda u: who.__setitem__("company", u)
    world.as_candidate = lambda u: who.__setitem__("candidate", u)
    try:
        yield world
    finally:
        app.dependency_overrides.pop(require_company_role, None)
        app.dependency_overrides.pop(require_candidate_role, None)


def seed_platform_problem(db, pid="two-sum", validated=True):
    db.store.setdefault("oa_problems", []).append({
        "id": pid, "title": "Two Sum", "difficulty": "Easy", "topics": ["Array"], "statement_html": "<p>Two sum.</p>",
        "constraints_html": "", "function_name": "twoSum", "params": ["nums", "target"], "starter_code": {},
        "languages": ["javascript", "python"], "compare": "exact", "validated": validated, "active": True,
        "status": "validated" if validated else "draft", "company_id": None,
    })
    rows = [([[2, 7, 11, 15], 9], [0, 1], True), ([[3, 2, 4], 6], [1, 2], True), ([[3, 3], 6], [0, 1], False),
            ([[-1, -2, -3, -4, -5], -8], [2, 4], False), ([[0, 4, 3, 0], 0], [0, 3], False)]
    db.store.setdefault("oa_problem_tests", []).extend(
        {"id": f"{pid}-t{i}", "problem_id": pid, "position": i, "args": a, "expected": e, "is_visible": v,
         "weight": 0 if v else 1}
        for i, (a, e, v) in enumerate(rows, start=1))


def coding_assessment(problem_ids=None, pool=None, points=100):
    q = {"problem_ids": pool, "points": points} if pool else {"problem_id": problem_ids, "points": points}
    return {"title": "OA", "invite_mode": "all",
            "sections": [{"title": "Coding", "kind": "coding", "duration_minutes": 30, "questions": [q]}]}
