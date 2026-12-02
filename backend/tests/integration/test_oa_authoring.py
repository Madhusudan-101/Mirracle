"""Company-authored OA problems: server-side validation, quality gate, ownership,
clone / edit / delete, and the rules for using a problem in an assessment."""
import shutil

import pytest

from oa_support import (ASSESSMENT_URL, SUM_JS, SUM_PY, START, coding_assessment, oa,  # noqa: F401
                        problem_body, seed_platform_problem, sum_tests)

URL = "/company/oa/problems"


def create(w, **overrides):
    return w.client.post(URL, json=problem_body(**overrides))


def rules(report):
    return {r["rule"]: r["ok"] for r in report["rules"]}


# ── validation ──────────────────────────────────────────────────────

def test_valid_problem_validates_and_stores_server_generated_expected_values(oa):
    body = problem_body(reference_solutions={"python": SUM_PY, "javascript": SUM_JS})
    assert all("expected" not in t for t in body["tests"])          # the company never types outputs
    r = oa.client.post(URL, json=body)
    assert r.status_code == 201, r.text
    p = r.json()
    assert p["status"] == "validated" and p["owner"] == "company" and p["validation_report"]["ok"] is True
    assert p["id"].startswith("co-sum-a-list-")
    assert "<script>" not in p["statement_html"] and "<code>nums</code>" in p["statement_html"]
    assert set(p["languages"]) == {"javascript", "python", "java", "cpp"}         # signature inferred
    stored = sorted(oa.db.store["oa_problem_tests"], key=lambda t: t["position"])
    assert [t["expected"] for t in stored] == [sum(t["args"][0]) for t in body["tests"]]
    assert [t["weight"] for t in stored[:2]] == [0, 0] and all(t["weight"] == 1 for t in stored[2:])
    row = oa.db.store["oa_problems"][0]
    assert row["company_id"] == "co-1" and row["validated"] is True and row["visibility"] == "private"
    assert {s["language"] for s in oa.db.store["oa_problem_solutions"]} == {"python", "javascript"}
    # Company code ran only through the sandbox backend, never the local judge directly.
    assert oa.calls.piston and oa.calls.local_direct == 0


@pytest.mark.parametrize("source,needle", [
    ("def sum_list(nums):\n    return nums[100]\n", "IndexError"),                    # crash
    ("def sum_list(nums):\n    while True:\n        pass\n", "timed out"),            # timeout
    ("def sum_list(nums):\n    return set(nums)\n", "plain JSON"),                     # not JSON
    ("def sum_list(nums):\n    return float('nan')\n", "isn't plain JSON"),            # NaN
    ("def sum_list(nums:\n", "doesn't compile"),                                        # syntax error
    ("def other(nums):\n    return 1\n", "is not defined"),                            # wrong function
], ids=["crash", "timeout", "set", "nan", "syntax", "missing-function"])
def test_broken_reference_is_rejected_with_a_useful_report(oa, source, needle):
    r = create(oa, reference_solutions={"python": source}, time_limit_ms=300)
    assert r.status_code == 201, r.text
    p = r.json()
    assert p["status"] == "rejected" and p["validation_report"]["ok"] is False
    assert any(needle in e for e in p["validation_report"]["errors"]), p["validation_report"]["errors"]
    assert not [t for t in oa.db.store.get("oa_problem_tests", []) if t["problem_id"] == p["id"]]
    assert oa.db.store["oa_problems"][0]["validated"] is False


def test_reference_returning_null_everywhere_is_rejected(oa):
    p = create(oa, reference_solutions={"python": "def sum_list(nums):\n    x = sum(nums)\n"}).json()
    assert p["status"] == "rejected" and rules(p["validation_report"])["outputs_not_all_null"] is False


def test_disagreeing_reference_solutions_are_rejected(oa):
    wrong_js = "function sumList(nums) { return nums.length > 3 ? 0 : nums.reduce((a, b) => a + b, 0); }"
    p = create(oa, reference_solutions={"python": SUM_PY, "javascript": wrong_js}).json()
    assert p["status"] == "rejected"
    run = p["validation_report"]["runs"]["javascript"]
    assert run["ok"] is False and run["disagreements"] and run["disagreements"][0]["python"] != run["disagreements"][0]["javascript"]
    assert any("disagrees" in e for e in p["validation_report"]["errors"])


@pytest.mark.skipif(not (shutil.which("javac") and shutil.which("g++")), reason="needs javac and g++")
def test_agreeing_java_and_cpp_references_validate(oa):
    java = "class Solution { public int sumList(int[] nums) { int s = 0; for (int x : nums) s += x; return s; } }"
    cpp = "class Solution { public: int sumList(vector<int>& nums) { int s = 0; for (int x : nums) s += x; return s; } };"
    p = create(oa, reference_solutions={"python": SUM_PY, "java": java, "cpp": cpp}).json()
    assert p["status"] == "validated", p["validation_report"]
    assert p["validation_report"]["runs"]["java"]["ok"] and p["validation_report"]["runs"]["cpp"]["ok"]


def test_unordered_compare_is_respected_across_languages(oa):
    py = "def sum_list(nums):\n    return sorted(nums)\n"
    js = "function sumList(nums) { return [...nums].reverse(); }"
    assert create(oa, compare="exact", reference_solutions={"python": py, "javascript": js}).json()["status"] == "rejected"
    assert create(oa, compare="unordered", reference_solutions={"python": py, "javascript": js}).json()["status"] == "validated"


# ── quality gate ────────────────────────────────────────────────────

@pytest.mark.parametrize("tests,failed", [
    (sum_tests(2, 3), {"min_tests"}),                                   # 5 tests
    (sum_tests(8, 0), {"visible_count", "hidden_count", "hidden_beyond_examples", "hidden_weight"}),
    (sum_tests(4, 6), {"visible_count"}),
    (sum_tests(1, 8), {"visible_count"}),
    (sum_tests(2, 2) + [{"args": [[7]], "is_visible": False}] * 4, {"no_duplicates"}),
    ([{**t, "weight": 0} for t in sum_tests(2, 7)], {"hidden_weight"}),
], ids=["too-few", "no-hidden", "too-many-visible", "one-visible", "duplicates", "zero-hidden-weight"])
def test_quality_gate_reports_each_failed_rule(oa, tests, failed):
    p = create(oa, tests=tests).json()
    assert p["status"] == "rejected"
    got = {k for k, ok in rules(p["validation_report"]).items() if not ok}
    assert got == failed, p["validation_report"]["rules"]


def test_hidden_cases_that_only_repeat_the_examples_fail(oa):
    vis = sum_tests(2, 0)
    copies = [{**vis[0], "is_visible": False}] * 3 + [{**vis[1], "is_visible": False}] * 3
    r = rules(create(oa, tests=vis + copies).json()["validation_report"])
    assert r["hidden_beyond_examples"] is False and r["no_duplicates"] is False


def test_bad_arity_is_rejected_without_running_code(oa):
    tests = sum_tests() + [{"args": [[1], 2], "is_visible": False}]
    p = create(oa, tests=tests).json()
    assert p["status"] == "rejected" and rules(p["validation_report"])["arity"] is False
    assert not oa.calls.piston


def test_request_validation(oa):
    assert create(oa, reference_solutions={"javascript": SUM_JS}).status_code == 422          # python required
    assert create(oa, reference_solutions={"python": SUM_PY, "ruby": "x"}).status_code == 422
    assert create(oa, function_name="class").status_code == 422
    assert create(oa, params=["nums", "nums"]).status_code == 422
    assert create(oa, time_limit_ms=50).status_code == 422 and create(oa, memory_mb=4096).status_code == 422
    assert create(oa, tests=sum_tests(2, 60)).status_code == 422                                  # > 50 tests


# ── sandbox only, and rate limited ──────────────────────────────────

def test_validation_fails_closed_without_the_sandboxed_judge(oa, monkeypatch):
    monkeypatch.setenv("OA_JUDGE_BACKEND", "local")
    r = create(oa)
    assert r.status_code == 503 and "sandbox" in r.json()["detail"]
    assert oa.calls.local_direct == 0 and not oa.calls.piston
    assert not oa.db.store.get("oa_problems") and not oa.db.store.get("llm_usage_daily")   # nothing saved or charged
    monkeypatch.setenv("OA_JUDGE_BACKEND", "piston")
    monkeypatch.delenv("OA_PISTON_URL")
    assert create(oa).status_code == 503


def test_validation_is_rate_limited_per_company(oa, monkeypatch):
    monkeypatch.setenv("OA_VALIDATE_DAILY_LIMIT", "2")
    assert [create(oa).status_code for _ in range(2)] == [201, 201]
    r = create(oa)
    assert r.status_code == 429 and "problem validation" in r.json()["detail"]
    oa.as_company("co-user-2")
    assert create(oa).status_code == 201                                     # another company's own budget


# ── ownership ───────────────────────────────────────────────────────

def test_company_cannot_read_edit_clone_delete_or_use_another_companys_problem(oa):
    a = create(oa).json()
    oa.as_company("co-user-2")
    c = oa.client
    assert c.get(f"{URL}/{a['id']}").status_code == 404
    assert c.put(f"{URL}/{a['id']}", json=problem_body()).status_code == 404
    assert c.post(f"{URL}/{a['id']}/clone").status_code == 404
    assert c.delete(f"{URL}/{a['id']}").status_code == 404
    assert a["id"] not in [p["id"] for p in c.get(URL, params={"include_drafts": True}).json()]
    oa.db.store["applications"][0]["company_id"] = "co-2"
    r = c.put(ASSESSMENT_URL, json=coding_assessment(a["id"]))
    assert r.status_code in (404, 422)          # job belongs to co-1 -> 404; either way it can't be used
    # Even through its own drive, co-2 can't reference co-1's problem.
    from app.routers.company import assessment as co_oa
    with pytest.raises(Exception) as e:
        co_oa._validate_and_build(co_oa.AssessmentIn(**coding_assessment(a["id"])).sections, "co-2")
    assert "Unknown problem" in str(e.value.detail)
    assert oa.db.store["oa_problems"][0]["title"] == "Sum a list"            # untouched


def test_owner_preview_shows_hidden_tests_but_platform_preview_does_not(oa):
    seed_platform_problem(oa.db)
    mine = create(oa).json()
    full = oa.client.get(f"{URL}/{mine['id']}").json()
    assert len(full["tests"]) == 9 and sum(not t["is_visible"] for t in full["tests"]) == 7
    assert full["reference_solutions"] == {"python": SUM_PY} and full["validation_report"]["ok"]
    platform = oa.client.get(f"{URL}/two-sum").json()
    assert "tests" not in platform and "reference_solutions" not in platform
    assert platform["hidden_test_count"] == 3 and "-1,-2,-3" not in str(platform).replace(" ", "")


def test_library_lists_platform_plus_own_and_drafts_on_request(oa):
    seed_platform_problem(oa.db)
    seed_platform_problem(oa.db, "raw-one", validated=False)
    good = create(oa).json()
    bad = create(oa, reference_solutions={"python": "def sum_list(nums):\n    return nums[99]\n"}).json()
    oa.as_company("co-user-2")
    other = create(oa).json()
    oa.as_company("co-user-1")
    ids = {p["id"]: p for p in oa.client.get(URL).json()}
    assert set(ids) == {"two-sum", good["id"]} and ids["two-sum"]["owner"] == "platform"
    drafts = {p["id"]: p for p in oa.client.get(URL, params={"include_drafts": True}).json()}
    assert set(drafts) == {"two-sum", good["id"], bad["id"]} and drafts[bad["id"]]["status"] == "rejected"
    assert other["id"] not in drafts
    assert {p["id"] for p in oa.client.get(URL, params={"mine": True}).json()} == {good["id"]}


# ── using problems in an assessment ─────────────────────────────────

def test_only_validated_problems_can_be_added_to_an_assessment(oa):
    rejected = create(oa, tests=sum_tests(2, 3)).json()
    assert rejected["status"] == "rejected"
    r = oa.client.put(ASSESSMENT_URL, json=coding_assessment(rejected["id"]))
    assert r.status_code == 422 and "validated" in r.json()["detail"]
    good = create(oa).json()
    draft = oa.client.post(f"{URL}/{good['id']}/clone").json()
    assert draft["status"] == "draft"
    assert oa.client.put(ASSESSMENT_URL, json=coding_assessment(draft["id"])).status_code == 422
    assert oa.client.put(ASSESSMENT_URL, json=coding_assessment(good["id"])).status_code == 200


# ── clone / edit / delete ───────────────────────────────────────────

def test_clone_of_a_rejected_own_problem_keeps_its_inputs_editable(oa):
    bad = create(oa, reference_solutions={"python": "def sum_list(nums):\n    return nums[99]\n"}).json()
    copy = oa.client.post(f"{URL}/{bad['id']}/clone").json()
    assert copy["tests"] == [] and len(copy["validation_report"]["cases"]) == 9


def test_candidate_problem_loader_never_carries_the_validation_report(oa):
    from app.routers.candidate.assessment import load_problems
    p = create(oa).json()
    assert "validation_report" in oa.db.store["oa_problems"][0]
    assert "validation_report" not in load_problems([p["id"]])[p["id"]]


def test_clone_platform_and_own_problems(oa):
    seed_platform_problem(oa.db)
    c = oa.client.post(f"{URL}/two-sum/clone").json()
    assert c["status"] == "draft" and c["owner"] == "company" and c["cloned_from"] == "two-sum"
    assert len(c["tests"]) == 5 and c["reference_solutions"] == {}       # no platform answer key
    mine = create(oa, reference_solutions={"python": SUM_PY, "javascript": SUM_JS}).json()
    c2 = oa.client.post(f"{URL}/{mine['id']}/clone").json()
    assert c2["reference_solutions"] == {"python": SUM_PY, "javascript": SUM_JS} and len(c2["tests"]) == 9
    body = problem_body(title="Sum a list v2")
    v = oa.client.put(f"{URL}/{c2['id']}", json=body).json()
    assert v["status"] == "validated" and v["title"] == "Sum a list v2"
    assert oa.client.get(f"{URL}/{mine['id']}").json()["title"] == "Sum a list"      # original untouched


def test_edit_revalidates_and_is_locked_once_an_assessment_has_started(oa):
    p = create(oa).json()
    edited = oa.client.put(f"{URL}/{p['id']}", json=problem_body(
        reference_solutions={"python": "def sum_list(nums):\n    return sum(nums) * 2\n"})).json()
    assert edited["status"] == "validated" and edited["tests"][0]["expected"] == 2 * sum(sum_tests()[0]["args"][0])
    # Not used anywhere: a failing version is saved as rejected, with its report.
    bad = oa.client.put(f"{URL}/{p['id']}", json=problem_body(tests=sum_tests(2, 3))).json()
    assert bad["status"] == "rejected" and bad["validation_report"]["ok"] is False
    oa.client.put(f"{URL}/{p['id']}", json=problem_body())
    # Used by an assessment that hasn't started: a failing version is refused, old one kept.
    assert oa.client.put(ASSESSMENT_URL, json=coding_assessment(p["id"])).status_code == 200
    r = oa.client.put(f"{URL}/{p['id']}", json=problem_body(tests=sum_tests(2, 3)))
    assert r.status_code == 422 and r.json()["detail"]["validation_report"]["ok"] is False
    assert oa.client.get(f"{URL}/{p['id']}").json()["status"] == "validated"
    # Once a candidate starts, the problem is frozen.
    oa.as_candidate("stu-1")
    assert oa.client.post("/candidate/oa/app-1/start", json=START).status_code == 200
    assert oa.client.put(f"{URL}/{p['id']}", json=problem_body()).status_code == 409


def test_delete_unused_problem_and_archive_used_one(oa):
    unused = create(oa).json()
    assert oa.client.delete(f"{URL}/{unused['id']}").json() == {"id": unused["id"], "archived": False, "deleted": True}
    assert unused["id"] not in [p["id"] for p in oa.db.store["oa_problems"]]
    used = create(oa).json()
    assert oa.client.put(ASSESSMENT_URL, json=coding_assessment(used["id"])).status_code == 200
    assert oa.client.delete(f"{URL}/{used['id']}").json()["archived"] is True
    assert used["id"] not in [p["id"] for p in oa.client.get(URL).json()]
    assert oa.client.get(ASSESSMENT_URL).json()["sections"][0]["questions"][0]["problem_id"] == used["id"]
