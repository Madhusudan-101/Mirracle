"""Integration: every route that calls an LLM (plus the external-API practice route) needs a
signed-in user, and every LLM route is metered by a per-user, per-UTC-day quota stored in the database
(public.consume_llm_quota — emulated by FakeDB, verified against real Postgres in test_llm_quota_sql.py)."""
from datetime import datetime, timedelta, timezone

import pytest

from app.services import llm_quota

# (method, path, kwargs) for every protected route. Ids in paths need not exist: auth runs first.
PROTECTED_ROUTES = [
    # LLM routes
    ("post", "/api/v1/analyze/someone", {}),
    ("post", "/api/v1/analyze-resume", {"files": {"file": ("r.pdf", b"%PDF-1.4", "application/pdf")},
                                        "data": {"target_role": "Backend"}}),
    ("post", "/api/v1/analyze-linkedin", {"files": {"file": ("l.pdf", b"%PDF-1.4", "application/pdf")}}),
    ("post", "/candidate/jobs/job-1/application-drafts", {}),
    ("get", "/candidate/jobs/applications/app-1/prep-plan", {}),
    ("post", "/candidate/applications/app-1/tailor-resume", {}),
    ("post", "/company/jobs/draft-description", {"json": {"brief": "A backend role building APIs"}}),
    ("post", "/company/ai-interviews/draft-rubric", {"json": {"role_title": "Backend"}}),
    # External-API route (LeetCode, no LLM, login only)
    ("post", "/api/practice/someone/recommendations", {}),
]


@pytest.fixture
def no_outbound(monkeypatch):
    """Any model or third-party call reached during an auth test is a failure."""
    import app.routers.candidate.analyze as analyze
    import app.routers.candidate.practice as practice

    async def boom(*a, **k):
        raise AssertionError("an external call was made without a valid token")

    for mod, names in (
        (analyze, ("fetch_github_raw_for_analysis", "fetch_leetcode_raw_for_analysis",
                   "fetch_codeforces_raw_for_analysis", "run_analysis", "analyze_resume", "analyze_linkedin")),
        (practice, ("fetch_leetcode_topic_tags",)),
    ):
        for n in names:
            monkeypatch.setattr(mod, n, boom)


@pytest.mark.parametrize("method,path,kwargs", PROTECTED_ROUTES, ids=[p for _, p, _ in PROTECTED_ROUTES])
def test_no_token_is_401(env, no_outbound, method, path, kwargs):
    r = getattr(env.client, method)(path, **kwargs)
    assert r.status_code == 401, r.text
    r = getattr(env.client, method)(path, headers={"Authorization": "Bearer not-a-real-token"}, **kwargs)
    assert r.status_code == 401, r.text
    assert env.db.rows("llm_usage_daily") == []


# ── quota behaviour ─────────────────────────────────────────────────

@pytest.fixture
def jd_model(monkeypatch):
    """Stand-in for the JD-draft model call; counts how often the model is really reached."""
    import app.routers.company.jobs as company_jobs
    calls = []

    async def fake_draft(**kw):
        calls.append(kw)
        return "## Overview\nA role."
    monkeypatch.setattr(company_jobs, "draft_job_description", fake_draft)
    return calls


@pytest.fixture
def clock(monkeypatch):
    state = {"now": datetime(2026, 12, 2, 23, 0, tzinfo=timezone.utc)}
    monkeypatch.setattr(llm_quota, "utc_now", lambda: state["now"])
    return state


def _draft(env, headers):
    return env.client.post("/company/jobs/draft-description", headers=headers,
                           json={"brief": "A backend role building APIs"})


def test_works_until_the_limit_then_429_with_reset_time(env, jd_model, clock, monkeypatch):
    monkeypatch.setenv("LLM_DAILY_LIMIT_DRAFTS", "3")
    hr, _ = env.company_user()
    assert [_draft(env, hr).status_code for _ in range(3)] == [200, 200, 200]

    r = _draft(env, hr)
    assert r.status_code == 429
    assert "Daily limit reached" in r.json()["detail"] and "3 per day" in r.json()["detail"]
    assert "2026-12-03 00:00 UTC" in r.json()["detail"]
    assert r.headers["X-Quota-Reset"] == "2026-12-03T00:00:00Z"
    assert r.headers["Retry-After"] == str(3600)            # 23:00 -> midnight
    assert len(jd_model) == 3                               # the 4th never reached the model
    assert env.db.one("llm_usage_daily", route_group="drafts")["call_count"] == 3


def test_limits_are_per_user(env, jd_model, clock, monkeypatch):
    monkeypatch.setenv("LLM_DAILY_LIMIT_DRAFTS", "1")
    hr1, _ = env.company_user("hr-1", "Acme")
    hr2, _ = env.company_user("hr-2", "Beta")
    assert _draft(env, hr1).status_code == 200
    assert _draft(env, hr1).status_code == 429
    assert _draft(env, hr2).status_code == 200              # another user is unaffected


def test_limit_resets_on_the_next_utc_day(env, jd_model, clock, monkeypatch):
    monkeypatch.setenv("LLM_DAILY_LIMIT_DRAFTS", "1")
    hr, _ = env.company_user()
    assert _draft(env, hr).status_code == 200
    assert _draft(env, hr).status_code == 429
    clock["now"] = datetime(2026, 12, 2, 23, 59, 59, tzinfo=timezone.utc)
    assert _draft(env, hr).status_code == 429               # still the same UTC day
    clock["now"] += timedelta(seconds=1)                    # 00:00:00 UTC
    assert _draft(env, hr).status_code == 200
    days = sorted(r["usage_date"] for r in env.db.rows("llm_usage_daily"))
    assert days == ["2026-12-02", "2026-12-03"]


def test_groups_are_counted_separately(env, jd_model, clock, monkeypatch):
    import app.routers.candidate.analyze as analyze
    monkeypatch.setenv("LLM_DAILY_LIMIT_ANALYSIS", "1")
    monkeypatch.setenv("LLM_DAILY_LIMIT_DRAFTS", "1")

    async def gh(user): return {"profile": {"login": user}, "repos": [], "events": []}
    async def none(user): raise ValueError("not found")
    monkeypatch.setattr(analyze, "fetch_github_raw_for_analysis", gh)
    monkeypatch.setattr(analyze, "fetch_leetcode_raw_for_analysis", none)
    monkeypatch.setattr(analyze, "format_for_analysis", lambda **kw: None)
    model_calls = []

    async def fake_run(formatted):
        model_calls.append(1)
        raise RuntimeError("GEMINI_API_KEY is not set")     # a 503 after the quota was charged
    monkeypatch.setattr(analyze, "run_analysis", fake_run)

    hr, _ = env.company_user()
    assert env.client.post("/api/v1/analyze/octo", headers=hr).status_code == 503
    r = env.client.post("/api/v1/analyze/octo", headers=hr)
    assert r.status_code == 429 and "AI analysis" in r.json()["detail"]
    assert len(model_calls) == 1
    assert _draft(env, hr).status_code == 200               # drafts has its own budget


def test_quota_store_failure_fails_closed(env, jd_model, clock):
    def broken(params): raise RuntimeError("function public.consume_llm_quota does not exist")
    env.db.rpc_handlers["consume_llm_quota"] = broken
    hr, _ = env.company_user()
    r = _draft(env, hr)
    assert r.status_code == 503 and "llm_usage_migration.sql" in r.json()["detail"]
    assert jd_model == []                                   # no unmetered model call


def test_invalid_env_limit_falls_back_to_default(monkeypatch):
    monkeypatch.setenv("LLM_DAILY_LIMIT_ANALYSIS", "lots")
    assert llm_quota.daily_limit(llm_quota.ANALYSIS) == 20
    monkeypatch.delenv("LLM_DAILY_LIMIT_DRAFTS", raising=False)
    assert llm_quota.daily_limit(llm_quota.DRAFTS) == 30
    monkeypatch.setenv("LLM_DAILY_LIMIT_DRAFTS", "5")
    assert llm_quota.daily_limit(llm_quota.DRAFTS) == 5


def test_cached_tailoring_run_is_free(env, monkeypatch):
    """A plain revisit returns the stored run and never reaches the model, so it is not counted."""
    monkeypatch.setenv("LLM_DAILY_LIMIT_DRAFTS", "0")       # any counted call would be refused
    cand = env.user("cand-1", "candidate")
    app_row = env.db.add("applications", student_id="cand-1", job_id="job-1", company_id="co-1", status="scored")
    env.db.add("resume_tailoring_runs", application_id=app_row["id"], student_id="cand-1",
               original_text="old", rewritten_text="new", segments_json=[])
    r = env.client.post(f"/candidate/applications/{app_row['id']}/tailor-resume", headers=cand)
    assert r.status_code == 200, r.text
    assert env.db.rows("llm_usage_daily") == []


def test_practice_works_with_a_token_and_is_not_metered(env, monkeypatch):
    import app.routers.candidate.practice as practice

    async def tags(username): return {"fundamental": [], "intermediate": [], "advanced": []}
    monkeypatch.setattr(practice, "fetch_leetcode_topic_tags", tags)
    cand = env.user("cand-1", "candidate")
    r = env.client.post("/api/practice/someone/recommendations", headers=cand)
    assert r.status_code == 200 and r.json()["weak_topics"] == []
    assert env.db.rows("llm_usage_daily") == []


def test_removed_profile_sync_routes_are_gone(env):
    """The unused /api/sync/* routes were removed: they are neither served nor documented."""
    cand = env.user("cand-1", "candidate")
    for platform in ("github", "leetcode", "codeforces"):
        assert env.client.post(f"/api/sync/{platform}/someone", headers=cand).status_code == 404
    paths = env.client.get("/openapi.json").json()["paths"]
    assert not [p for p in paths if p.startswith("/api/sync")]
    assert "/api/v1/analyze-resume" in paths and "/api/practice/{username}/recommendations" in paths
