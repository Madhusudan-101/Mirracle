"""Weighted scoring, per-problem judge limits and question pools (draw per candidate)."""
from types import SimpleNamespace

import pytest

from app.routers.candidate import assessment as cand_oa
from app.routers.candidate.assessment_code import weighted_score
from app.services.candidate import oa_judge
from oa_support import (ASSESSMENT_URL, START, SUM_PY, coding_assessment, oa,  # noqa: F401
                        problem_body, sum_tests)

URL = "/company/oa/problems"
MAX_PY = "def max_of(nums):\n    return max(nums)\n"


def make_problem(w, **overrides):
    r = w.client.post(URL, json=problem_body(**overrides))
    assert r.status_code == 201 and r.json()["status"] == "validated", r.text
    return r.json()


def start(w, student):
    w.as_candidate(student)
    app_id = "app-" + student.split("-")[1]
    r = w.client.post(f"/candidate/oa/{app_id}/start", json=START)
    assert r.status_code == 200, r.text
    return app_id, r.json()


def submit(w, app_id, qid, source, language="python"):
    r = w.client.post(f"/candidate/oa/{app_id}/questions/{qid}/submit", json={"language": language, "source": source})
    assert r.status_code == 200, r.text
    return r.json()


# ── weighted scoring ────────────────────────────────────────────────

def _outcomes(statuses):
    return [oa_judge.CaseOutcome(i, s) for i, s in enumerate(statuses)]


def test_weighted_score_unit():
    tests = [{"is_visible": True, "weight": 0}, {"is_visible": True, "weight": 0},
             {"is_visible": False, "weight": 1}, {"is_visible": False, "weight": 3}]
    # Samples (weight 0) earn nothing.
    assert weighted_score(100, tests, _outcomes(["pass", "pass", "fail", "fail"])) == (0.0, 0.0, 4.0)
    # The heavier case earns more than the light one.
    assert weighted_score(100, tests, _outcomes(["fail", "fail", "pass", "fail"]))[0] == 25.0
    assert weighted_score(100, tests, _outcomes(["fail", "fail", "fail", "pass"]))[0] == 75.0
    # Rows without a weight column: visible 0, hidden 1.
    legacy = [{"is_visible": True}, {"is_visible": False}, {"is_visible": False}]
    assert weighted_score(90, legacy, _outcomes(["pass", "pass", "fail"])) == (45.0, 1.0, 2.0)
    # Zero total weight: no crash, nothing awarded.
    zero = [{"is_visible": True, "weight": 0}, {"is_visible": False, "weight": 0}]
    assert weighted_score(100, zero, _outcomes(["pass", "pass"])) == (0.0, 0.0, 0.0)
    assert weighted_score(100, [], []) == (0.0, 0.0, 0.0)


def test_submissions_are_scored_by_test_weight(oa):
    tests = sum_tests(2, 7)
    tests[-1]["weight"] = 5                                 # the largest input (9 numbers) is the "hard" case
    p = make_problem(oa, tests=tests)
    assert oa.client.put(ASSESSMENT_URL, json=coding_assessment(p["id"])).status_code == 200
    app_id, session = start(oa, "stu-1")
    qid = session["section"]["questions"][0]["id"]

    only_samples = submit(oa, app_id, qid, "def sum_list(nums):\n    return sum(nums) if len(nums) <= 2 else -1\n")
    assert only_samples["passed"] == 2 and only_samples["score"] == 0.0             # visible examples earn nothing

    easy_only = submit(oa, app_id, qid, "def sum_list(nums):\n    return sum(nums) if len(nums) < 9 else -1\n")
    hard_only = submit(oa, app_id, qid, "def sum_list(nums):\n    return sum(nums) if len(nums) in (1, 2, 9) else -1\n")
    # 6 light hidden cases (weight 1 each) vs 1 hard case (weight 5); total hidden weight 11.
    assert easy_only["score"] == round(100 * 6 / 11, 2) and easy_only["passed_weight"] == 6
    assert hard_only["score"] == round(100 * 5 / 11, 2) and hard_only["total_weight"] == 11
    full = submit(oa, app_id, qid, SUM_PY)
    assert full["score"] == 100.0 and full["verdict"] == "accepted"
    rows = oa.db.store["oa_submissions"]
    assert [(r["passed"], r["total"]) for r in rows] == [(2, 9), (8, 9), (3, 9), (9, 9)]   # counts unchanged
    assert [r["passed_weight"] for r in rows] == [0, 6, 5, 11] and all(r["total_weight"] == 11 for r in rows)


# ── per-problem limits ──────────────────────────────────────────────

SLOW_PY = "import time\ndef sum_list(nums):\n    time.sleep(0.6)\n    return sum(nums)\n"


def test_per_problem_time_limit_is_applied(oa):
    tight = make_problem(oa, title="Sum fast", time_limit_ms=300, memory_mb=256, tests=sum_tests(2, 6))
    loose = make_problem(oa, title="Sum slow ok", tests=sum_tests(2, 6))
    assert oa.client.put(ASSESSMENT_URL, json=coding_assessment(tight["id"])).status_code == 200
    app_id, session = start(oa, "stu-1")
    qid = session["section"]["questions"][0]["id"]
    oa.calls.piston.clear()
    r = submit(oa, app_id, qid, SLOW_PY)
    assert r["verdict"] == "time_limit" and r["score"] == 0.0
    sent = oa.calls.piston[-1]
    assert sent["limits"].case_ms() == 300 and '"per_case_ms": 300' in sent["stdin"]
    assert sent["limits"].memory_bytes("python") == 256 * 1024 * 1024
    # The same code within the default per-case limit (2 s) passes on a problem without its own limit.
    run = oa_judge.judge("python", SLOW_PY, "sumList", [{"args": [[1, 2]], "expected": 3}],
                         limits=oa_judge.limits_for(loose))
    assert oa_judge.overall_verdict(run) == "accepted"


def test_limits_defaults_and_memory_floors():
    assert oa_judge.Limits().case_ms() == oa_judge.PER_CASE_SECONDS * 1000
    assert oa_judge.Limits().memory_bytes("python") == oa_judge.MEMORY_LIMIT_BYTES
    small = oa_judge.limits_for({"time_limit_ms": 750, "memory_mb": 128})
    assert small.case_ms() == 750 and small.memory_bytes("cpp") == 128 << 20
    assert small.memory_bytes("java") == 256 << 20 and small.memory_bytes("javascript") == 256 << 20


# ── pools ───────────────────────────────────────────────────────────

def test_pool_draw_is_stable_and_spreads_across_candidates():
    q = {"id": "q-1", "problem_id": "a", "problem_pool": ["a", "b", "c"]}
    draws = {app: cand_oa.draw_for(app, q) for app in (f"app-{i}" for i in range(60))}
    assert all(cand_oa.draw_for(app, q) == d for app, d in draws.items())          # reproducible
    assert set(draws.values()) == {"a", "b", "c"}                                   # differs across candidates
    other_q = {**q, "id": "q-2"}
    assert any(cand_oa.draw_for(a, other_q) != d for a, d in draws.items())        # per question, not just per candidate
    # A stored draw wins; a missing one is recomputed identically; no pool -> problem_id.
    att = {"application_id": "app-7", "problem_draw": {"q-1": "c"}}
    assert cand_oa.problem_for(att, q) == "c"
    assert cand_oa.problem_for({"application_id": "app-7"}, q) == draws["app-7"]
    assert cand_oa.problem_for(att, {"id": "q-9", "problem_id": "solo"}) == "solo"
    assert cand_oa.problem_for({"application_id": "app-7", "problem_draw": {"q-1": "zzz"}}, q) == draws["app-7"]


def test_pool_draw_is_persisted_and_used_for_session_and_grading(oa):
    a = make_problem(oa, title="Sum a list")
    b = make_problem(oa, title="Max of a list", function_name="maxOf", reference_solutions={"python": MAX_PY})
    r = oa.client.put(ASSESSMENT_URL, json=coding_assessment(pool=[a["id"], b["id"]]))
    assert r.status_code == 200, r.text
    assert r.json()["sections"][0]["questions"][0]["problem_ids"] == [a["id"], b["id"]]
    seen = {}
    for i in range(1, 13):
        app_id, session = start(oa, f"stu-{i}")
        q = session["section"]["questions"][0]
        attempt = next(x for x in oa.db.store["oa_attempts"] if x["application_id"] == app_id)
        drawn = attempt["problem_draw"][q["id"]]
        assert drawn in (a["id"], b["id"]) and q["problem"]["id"] == drawn
        assert q["title"] == ("Sum a list" if drawn == a["id"] else "Max of a list")
        again = oa.client.get(f"/candidate/oa/{app_id}/session").json()["section"]["questions"][0]
        assert again["problem"]["id"] == drawn                                          # reload: same problem
        seen.setdefault(drawn, app_id)
    assert set(seen) == {a["id"], b["id"]}                                              # both problems were drawn

    # Grading uses the candidate's own problem: the max solution passes only where max was drawn.
    for drawn, app_id in seen.items():
        oa.as_candidate("stu-" + app_id.split("-")[1])
        qid = oa.client.get(f"/candidate/oa/{app_id}/session").json()["section"]["questions"][0]["id"]
        src = MAX_PY if drawn == b["id"] else SUM_PY
        assert submit(oa, app_id, qid, src)["verdict"] == "accepted"
    # The company's result detail names the problem each candidate was given.
    for drawn, app_id in seen.items():
        d = oa.client.get(f"{ASSESSMENT_URL}/results/{app_id}").json()
        assert d["questions"][0]["problem_id"] == drawn


def test_pool_members_must_be_usable_distinct_and_in_a_coding_section(oa):
    a = make_problem(oa)
    b = make_problem(oa, title="Max of a list", function_name="maxOf", reference_solutions={"python": MAX_PY})
    draft = oa.client.post(f"{URL}/{a['id']}/clone").json()
    oa.as_company("co-user-2")
    foreign = make_problem(oa, title="Theirs")
    oa.as_company("co-user-1")
    put = lambda body: oa.client.put(ASSESSMENT_URL, json=body)
    assert put(coding_assessment(pool=[a["id"], draft["id"]])).status_code == 422          # unvalidated member
    assert put(coding_assessment(pool=[a["id"], foreign["id"]])).status_code == 422        # another company's
    assert put(coding_assessment(pool=[a["id"], a["id"]])).status_code == 422              # duplicate
    assert put(coding_assessment(pool=[a["id"]])).status_code == 422                       # a pool needs 2+
    mcq_section = coding_assessment(pool=[a["id"], b["id"]])
    mcq_section["sections"][0]["kind"] = "mcq"
    assert put(mcq_section).status_code == 422
    both = coding_assessment(pool=[a["id"], b["id"]])
    both["sections"][0]["questions"][0]["problem_id"] = a["id"]
    assert put(both).status_code == 422                                                    # problem_id AND a pool


def test_single_problem_questions_are_unchanged(oa):
    p = make_problem(oa)
    assert oa.client.put(ASSESSMENT_URL, json=coding_assessment(p["id"])).status_code == 200
    app_id, session = start(oa, "stu-3")
    assert session["section"]["questions"][0]["problem"]["id"] == p["id"]
    attempt = next(x for x in oa.db.store["oa_attempts"] if x["application_id"] == app_id)
    assert attempt["problem_draw"] is None
    assert oa.db.store["oa_questions"][0].get("problem_pool") is None


def test_similarity_only_compares_candidates_given_the_same_problem(oa):
    a = make_problem(oa, title="Sum a list")
    b = make_problem(oa, title="Max of a list", function_name="maxOf", reference_solutions={"python": MAX_PY})
    assert oa.client.put(ASSESSMENT_URL, json=coding_assessment(pool=[a["id"], b["id"]])).status_code == 200
    by_problem = {}
    for i in range(1, 9):
        app_id, session = start(oa, f"stu-{i}")
        q = session["section"]["questions"][0]
        by_problem.setdefault(q["problem"]["id"], []).append((app_id, q["id"]))
    # Everyone submits the identical (long enough to fingerprint) program.
    shared = ("def solve(nums):\n    total = 0\n    best = None\n    for value in nums:\n        total += value\n"
              "        if best is None or value > best:\n            best = value\n    return total, best\n\n"
              "def sum_list(nums):\n    return solve(nums)[0]\n\ndef max_of(nums):\n    return solve(nums)[1]\n")
    for group in by_problem.values():
        for app_id, qid in group:
            oa.as_candidate("stu-" + app_id.split("-")[1])
            submit(oa, app_id, qid, shared)
    rep = oa.client.get(f"{ASSESSMENT_URL}/similarity", params={"min_similarity": 0.3}).json()
    pairs = [(m["a"]["application_id"], m["b"]["application_id"]) for q in rep["questions"] for m in q["pairs"]]
    groups = {app_id: pid for pid, g in by_problem.items() for app_id, _ in g}
    assert pairs and all(groups[x] == groups[y] for x, y in pairs)
