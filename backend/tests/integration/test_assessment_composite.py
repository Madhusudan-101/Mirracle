"""Integration: a submitted OA feeds the assessment dimension of the candidate's job score,
and the OA submission triggers a re-score (mirrors the company-AI-interview fix)."""
import asyncio
from types import SimpleNamespace

import pytest

from app.services.candidate.job_scoring_agent import JobScoringResult

WEIGHTS = dict(resume_weight=40, github_weight=20, leetcode_weight=20, interview_weight=0, assessment_weight=20)


def model_result(assessment=99, resume=80, github=60, leetcode=50):
    """Stand-in for the model. Its assessment number is deliberately NOT the real one."""
    d = lambda v: {"score": v, "rationale": "model text", "evidence": []}
    return JobScoringResult.model_validate({
        "dimensions": {"resume": d(resume), "github": d(github), "leetcode": d(leetcode),
                       "interview": d(None), "assessment": d(assessment)},
        "skills_match": {"matched": [], "missing": [], "coverage_pct": 0},
        "placement_probability": 70,
        "recruiter_verdict": {"label": "Fit", "summary": "ok", "recommendation": "consider"},
    })


@pytest.fixture
def scoring(monkeypatch):
    import app.services.candidate.application_scoring_service as svc
    state = SimpleNamespace(calls=[], result=model_result())

    async def fake_score(**kw):
        state.calls.append(kw)
        return state.result

    prev = SimpleNamespace(resume_text="Python dev",
                           portfolio={"github": {"login": "c"}, "leetcode": {"total_solved": 50}, "codeforces": None},
                           result={})
    monkeypatch.setattr(svc, "score_application", fake_score)
    monkeypatch.setattr(svc, "load_previous_analysis", lambda sid: prev)
    return state


@pytest.fixture
def world(env, scoring):
    """A company, job and an application the candidate has already been shortlisted for."""
    hr, company = env.company_user("hr-1", "Acme")
    job = env.db.add("jobs", company_id=company["id"], title="Backend", description="APIs", domain="tech",
                     experience_level="fresher", location="Pune", status="live", visibility="all")
    env.db.add("job_weights", job_id=job["id"], **WEIGHTS)
    env.user("stu-1", "candidate")
    app_row = env.db.add("applications", student_id="stu-1", job_id=job["id"], company_id=company["id"],
                         status="shortlisted", applied_at="2026-01-01")
    return SimpleNamespace(hr=hr, company=company, job=job, app=app_row)


def analysis_for(env, w):
    return env.db.one("application_analyses", application_id=w.app["id"])


# ── get_assessment_signal reads oa_attempts ──────────────────────────

def test_only_submitted_attempts_feed_the_signal(env, world):
    from app.services.candidate.assessment_signal import get_assessment_signal
    # No attempt yet.
    assert get_assessment_signal(world.app["id"]) is None
    # In progress: still nothing.
    env.db.add("oa_attempts", id="att-1", application_id=world.app["id"], student_id="stu-1", assessment_id="ass-1",
               status="in_progress", score=30, max_score=100)
    assert get_assessment_signal(world.app["id"]) is None
    # Flip to submitted: the signal is the percentage, integrity counts rode along.
    env.db.one("oa_attempts", id="att-1").update({
        "status": "submitted", "score": 60, "max_score": 100,
        "submitted_at": "2026-12-02T10:00:00Z",
        "tab_switches": 2, "fullscreen_exits": 1, "paste_events": 0,
        "snapshots_no_face": 1, "snapshots_multi_face": 0,
    })
    sig = get_assessment_signal(world.app["id"])
    assert sig["score"] == 60 and sig["source"] == "online_assessment"
    assert sig["integrity"]["tab_switches"] == 2 and sig["integrity"]["snapshots_no_face"] == 1


# ── run_scoring picks up the signal ──────────────────────────────────

def test_rescore_picks_up_the_submitted_oa_and_overwrites_the_model_number(env, world, scoring):
    env.db.add("oa_attempts", application_id=world.app["id"], student_id="stu-1", assessment_id="ass-1",
               status="submitted", score=70, max_score=100,
               submitted_at="2026-12-02T10:00:00Z",
               tab_switches=0, fullscreen_exits=0, paste_events=0,
               snapshots_no_face=0, snapshots_multi_face=0)
    import app.services.candidate.application_scoring_service as svc
    asyncio.run(svc.run_scoring_for_application(world.app["id"], rescore=True))
    kw = scoring.calls[-1]
    assert kw["available"]["assessment"] is True
    assert kw["assessment_signal"]["score"] == 70 and kw["assessment_signal"]["source"] == "online_assessment"
    a = analysis_for(env, world)
    # The model said 99 for assessment; the stored dimension is the OA's own 70.
    assert a["analysis_json"]["dimensions"]["assessment"]["score"] == 70
    assert a["analysis_json"]["dimensions"]["assessment"]["source"] == "online_assessment"
    # Composite: resume 40, github 20, leetcode 20, assessment 20 all weighted; interview 0 is not.
    assert a["weighted_composite"] == round((80 * 40 + 60 * 20 + 50 * 20 + 70 * 20) / 100, 2)
    assert a["weight_coverage_pct"] == 100.0
    assert "assessment" not in a["unavailable_dimensions"]
    # scoring_meta surfaces the assessment to the recruiter panel.
    meta = a["analysis_json"]["scoring_meta"]["assessment"]
    assert meta["score"] == 70 and meta["raw_score"] == 70.0 and meta["submitted_at"]


def test_without_an_oa_the_assessment_stays_unavailable(env, world, scoring):
    import app.services.candidate.application_scoring_service as svc
    asyncio.run(svc.run_scoring_for_application(world.app["id"], rescore=True))
    a = analysis_for(env, world)
    assert a["analysis_json"]["dimensions"]["assessment"]["score"] is None
    assert "assessment" in a["unavailable_dimensions"]
    assert a["analysis_json"]["scoring_meta"]["assessment"] is None


def test_integrity_flags_never_change_the_score(env, world, scoring):
    import copy
    env.db.add("oa_attempts", application_id=world.app["id"], student_id="stu-1", assessment_id="ass-1",
               status="submitted", score=70, max_score=100, submitted_at="2026-12-02T10:00:00Z",
               tab_switches=0, fullscreen_exits=0, paste_events=0,
               snapshots_no_face=0, snapshots_multi_face=0)
    import app.services.candidate.application_scoring_service as svc
    asyncio.run(svc.run_scoring_for_application(world.app["id"], rescore=True))
    clean = copy.deepcopy(analysis_for(env, world))
    env.db.one("oa_attempts", application_id=world.app["id"]).update({
        "tab_switches": 9, "fullscreen_exits": 7, "paste_events": 20,
        "snapshots_no_face": 3, "snapshots_multi_face": 1,
    })
    asyncio.run(svc.run_scoring_for_application(world.app["id"], rescore=True))
    flagged = analysis_for(env, world)
    assert flagged["weighted_composite"] == clean["weighted_composite"]
    assert flagged["analysis_json"]["dimensions"]["assessment"]["score"] == 70
    # Only the integrity counts shown to the recruiter change.
    before = clean["analysis_json"]["scoring_meta"]["assessment"]["integrity"]
    after = flagged["analysis_json"]["scoring_meta"]["assessment"]["integrity"]
    assert before["tab_switches"] == 0 and after["tab_switches"] == 9


# ── _finalize triggers the rescore when an OA is submitted ───────────

def test_finishing_an_oa_queues_a_rescore_of_the_application(monkeypatch):
    """`_finalize` in the candidate OA router fires a background rescore. This checks that
    `_trigger_rescore` does call into `run_scoring_for_application`."""
    import app.routers.candidate.assessment as cand_oa
    import app.services.candidate.application_scoring_service as svc
    calls = []
    # The real trigger spawns a thread that runs asyncio.run on our coroutine; run it inline for the test.
    async def fake(application_id, rescore=False):
        calls.append((application_id, rescore))
    monkeypatch.setattr(svc, "run_scoring_for_application", fake)
    import threading, time
    real_thread = threading.Thread
    joined = []

    class JoinedThread(real_thread):
        def start(self):
            super().start()
            joined.append(self)
    monkeypatch.setattr(cand_oa.threading, "Thread", JoinedThread)
    cand_oa._trigger_rescore("app-xyz")
    for t in joined:
        t.join(timeout=5)
    time.sleep(0.05)
    assert calls == [("app-xyz", True)]


def test_a_failed_rescore_never_fails_the_oa_submission(monkeypatch):
    """A broken rescore must not leak out of the trigger (the OA submit route must still return)."""
    import app.routers.candidate.assessment as cand_oa
    import app.services.candidate.application_scoring_service as svc
    async def boom(*a, **k):
        raise RuntimeError("boom")
    monkeypatch.setattr(svc, "run_scoring_for_application", boom)
    # The trigger is fire-and-forget; must not raise.
    cand_oa._trigger_rescore("app-xyz")
