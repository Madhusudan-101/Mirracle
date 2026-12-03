"""Integration: a company's own AI interview for a job drives dimensions.interview of the
candidate's job score, the report submission triggers a re-score, and the result says which
source was used. Without a company interview the practice average is used, as before."""
from types import SimpleNamespace

import pytest

from ai_interview_support import (AUTH, BASE, candidate, consents, emails, invite, livekit,  # noqa: F401
                                  make_template, report, room_of, start)

WEIGHTS = dict(resume_weight=40, github_weight=20, leetcode_weight=20, interview_weight=20, assessment_weight=0)


def model_result(interview=55, resume=80, github=60, leetcode=50):
    """What the stand-in model returns. Its interview number is deliberately NOT the real one."""
    from app.services.candidate.job_scoring_agent import JobScoringResult
    d = lambda v: {"score": v, "rationale": "model text", "evidence": []}
    return JobScoringResult.model_validate({
        "dimensions": {"resume": d(resume), "github": d(github), "leetcode": d(leetcode),
                       "interview": d(interview), "assessment": d(None)},
        "skills_match": {"matched": [], "missing": [], "coverage_pct": 0},
        "placement_probability": 70,
        "recruiter_verdict": {"label": "Fit", "summary": "ok", "recommendation": "consider"},
    })


@pytest.fixture
def scoring(monkeypatch):
    import app.services.candidate.application_scoring_service as svc
    state = SimpleNamespace(calls=[], fail=False, result=model_result())

    async def fake_score(**kw):
        state.calls.append(kw)
        if state.fail:
            raise ValueError("model exploded")
        return state.result

    prev = SimpleNamespace(resume_text="Python dev",
                           portfolio={"github": {"login": "c"}, "leetcode": {"total_solved": 50}, "codeforces": None},
                           result={})
    monkeypatch.setattr(svc, "score_application", fake_score)
    monkeypatch.setattr(svc, "load_previous_analysis", lambda sid: prev)
    return state


@pytest.fixture
def world(env, scoring):
    """A company with a job and a job-linked interview template, and a candidate who applied
    and was shortlisted."""
    hr, company = env.company_user("hr-1", "Acme")
    job = env.db.add("jobs", company_id=company["id"], title="Backend Engineer", description="APIs", domain="tech",
                     experience_level="fresher", location="Pune", status="live", visibility="all")
    env.db.add("job_weights", job_id=job["id"], **WEIGHTS)
    ch = candidate(env)                                         # stu-1 / ada@x.dev
    app_row = env.db.add("applications", student_id="stu-1", job_id=job["id"], company_id=company["id"],
                         status="shortlisted", applied_at="2026-01-01")
    template = make_template(env, hr, job_id=job["id"])
    return SimpleNamespace(hr=hr, company=company, job=job, ch=ch, app=app_row, template=template)


def finish_interview(env, w, *, by_application=True, **report_over):
    if by_application:
        invite(env, w.hr, w.template["id"], application_ids=[w.app["id"]])
    else:
        invite(env, w.hr, w.template["id"], "ada@x.dev")
    inv = env.db.one("ai_interview_invites", template_id=w.template["id"])
    assert start(env, w.ch, inv["id"]).status_code == 200
    r = report(env, room_of(env, inv["id"]), **report_over)
    assert r.status_code == 201, r.text
    return inv


def analysis(env, w):
    return env.db.one("application_analyses", application_id=w.app["id"])


def test_company_interview_report_triggers_a_rescore_that_uses_it(env, world, scoring):
    finish_interview(env, world, overall_score=82)
    assert len(scoring.calls) == 1                                   # re-scored in the background
    signal = scoring.calls[0]["mock_interview_signal"]
    assert signal["source"] == "company_interview" and signal["score"] == 82
    assert signal["competency_scores"][0]["name"] == "System design"
    assert signal["integrity_flag_count"] == 0 and signal["completed_at"]
    assert scoring.calls[0]["available"]["interview"] is True
    a = analysis(env, world)
    # The stand-in model said 55; the stored interview score is the interview's own 82 ...
    assert a["analysis_json"]["dimensions"]["interview"]["score"] == 82
    # ... and it drives the composite: (80*40 + 60*20 + 50*20 + 82*20) / 100.
    assert a["weighted_composite"] == 70.4
    assert a["analysis_json"]["dimensions"]["interview"]["source"] == "company_interview"
    assert a["analysis_json"]["dimensions"]["interview"]["rationale"].startswith("From this company's own AI interview")
    # The re-score never moves the candidate backwards in the hiring flow.
    assert env.db.one("applications", id=world.app["id"])["status"] == "shortlisted"


def test_email_invite_is_matched_to_the_application_through_the_jobs_template(env, world, scoring):
    finish_interview(env, world, by_application=False, overall_score=64)
    assert env.db.one("ai_interview_invites", template_id=world.template["id"]).get("application_id") is None
    assert scoring.calls and scoring.calls[0]["mock_interview_signal"]["score"] == 64


def test_partial_report_does_not_rescore_or_count(env, world, scoring):
    finish_interview(env, world, partial=True, overall_score=90)
    assert scoring.calls == []
    from app.services.candidate.company_interview_signal import get_company_interview_signal
    assert get_company_interview_signal("stu-1", world.job["id"], world.app["id"]) is None


def test_a_failed_rescore_never_fails_the_report_or_changes_the_application(env, world, scoring):
    scoring.fail = True
    finish_interview(env, world)                                     # asserts the 201 itself
    assert env.db.one("applications", id=world.app["id"])["status"] == "shortlisted"
    assert env.db.rows("application_analyses") == []


def test_integrity_flags_are_counted_but_do_not_change_the_score(env, world, scoring):
    inv = finish_interview(env, world, overall_score=82)
    room = room_of(env, inv["id"])
    for kind in ("tab_hidden", "camera_lost", "camera_restored", "multiple_faces"):
        env.db.add("ai_voice_interview_integrity_events", room_id=room, student_id="stu-1", kind=kind)
    from app.services.candidate.company_interview_signal import get_company_interview_signal
    signal = get_company_interview_signal("stu-1", world.job["id"], world.app["id"])
    assert signal["integrity_flag_count"] == 3 and signal["score"] == 82      # "restored" is not a flag


def test_without_a_company_interview_the_practice_average_is_used(env, world, scoring):
    env.db.add("ai_voice_interview_reports", student_id="stu-1", domain="dsa", partial=False, overall_score=61,
               room_id="practice-1", candidate_visible=True)
    import app.services.candidate.application_scoring_service as svc
    import asyncio
    asyncio.run(svc.run_scoring_for_application(world.app["id"], rescore=True))
    signal = scoring.calls[-1]["mock_interview_signal"]
    assert signal["source"] == "practice_average" and signal["score"] == 61
    assert analysis(env, world)["analysis_json"]["dimensions"]["interview"]["score"] == 61
    assert analysis(env, world)["analysis_json"]["dimensions"]["interview"]["source"] == "practice_average"


def test_no_interview_data_leaves_the_interview_dimension_null(env, world, scoring):
    import app.services.candidate.application_scoring_service as svc
    import asyncio
    asyncio.run(svc.run_scoring_for_application(world.app["id"], rescore=True))
    a = analysis(env, world)
    assert scoring.calls[-1]["available"]["interview"] is False
    assert a["analysis_json"]["dimensions"]["interview"]["score"] is None
    assert "interview" in a["unavailable_dimensions"]


def test_another_companys_interview_never_counts(env, world, scoring):
    other_hr, other = env.company_user("hr-2", "Other")
    other_job = env.db.add("jobs", company_id=other["id"], title="X", description="x", domain="tech",
                           experience_level="fresher", location="P", status="live", visibility="all")
    t = make_template(env, other_hr, job_id=other_job["id"])
    invite(env, other_hr, t["id"], "ada@x.dev")
    inv = env.db.one("ai_interview_invites", template_id=t["id"])
    assert start(env, world.ch, inv["id"]).status_code == 200
    assert report(env, room_of(env, inv["id"]), overall_score=99).status_code == 201
    from app.services.candidate.company_interview_signal import get_company_interview_signal
    assert get_company_interview_signal("stu-1", world.job["id"], world.app["id"]) is None


# ── grading audit (evidence anchoring) and practice presets ────────

def test_practice_sessions_carry_the_tracks_preset_rubric_company_sessions_do_not(env, world):
    import json
    from ai_interview_support import CAND, FakeLK
    from app.services.ai_interview.rubric import PRESETS
    r = env.client.post(f"{CAND}/session", headers=world.ch, json={"domain": "web_dev", **consents()})
    assert r.status_code == 200, r.text
    meta = json.loads(FakeLK.created[-1].metadata)
    assert meta["practice_rubrics"] == {"web_dev": PRESETS["web_dev"]["competencies"]}
    invite(env, world.hr, world.template["id"], application_ids=[world.app["id"]])
    inv = env.db.one("ai_interview_invites", template_id=world.template["id"])
    assert start(env, world.ch, inv["id"]).status_code == 200
    company_meta = json.loads(FakeLK.created[-1].metadata)
    assert "practice_rubrics" not in company_meta and company_meta["rubric"]


def test_evidence_and_not_assessed_scores_are_stored(env, world, scoring):
    inv = finish_interview(env, world, overall_score=None, technical_score=70,
                           score_evidence={"technical": "Sharded by hash.", "bogus": "x"},
                           not_assessed=["overall", "communication"])
    row = env.db.one("ai_voice_interview_reports", room_id=room_of(env, inv["id"]))
    assert row["score_evidence"] == {"technical": "Sharded by hash."}
    assert row["not_assessed"] == ["overall", "communication"] and row["overall_score"] is None


def test_report_is_kept_when_the_grading_columns_do_not_exist_yet(env, world, scoring, monkeypatch):
    import app.routers.shared.ai_interview_reports as rep
    real = env.db.table
    calls = []

    def table(name):
        q = real(name)
        if name != "ai_voice_interview_reports":
            return q
        original = q.execute

        def execute():
            if q.op == "upsert" and "score_evidence" in (q.payload or {}):
                calls.append("rejected")
                raise rep.APIError({"message": "column score_evidence does not exist", "code": "PGRST204",
                                    "hint": None, "details": None})
            return original()
        q.execute = execute
        return q
    monkeypatch.setattr(rep.db_client, "table", table)
    inv = finish_interview(env, world, score_evidence={"overall": "Q1 A1"})
    row = env.db.one("ai_voice_interview_reports", room_id=room_of(env, inv["id"]))
    assert calls == ["rejected"] and row["overall_score"] == 71 and "score_evidence" not in row


def test_grader_agreement_is_stored_and_shown_to_the_company(env, world, scoring):
    inv = finish_interview(env, world, grader_runs=3, grader_spread=22.5, low_grader_agreement=True,
                           score_evidence={"overall": "Q1 A1"}, not_assessed=["technical"])
    row = env.db.one("ai_voice_interview_reports", room_id=room_of(env, inv["id"]))
    assert (row["grader_runs"], row["grader_spread"], row["low_grader_agreement"]) == (3, 22.5, True)
    detail = env.client.get(f"{BASE}/{world.template['id']}/results/{inv['id']}", headers=world.hr).json()
    assert detail["report"]["grading"] == {
        "score_evidence": {"overall": "Q1 A1"}, "not_assessed": ["technical"],
        "grader_runs": 3, "grader_spread": 22.5, "low_grader_agreement": True}


def test_older_reports_without_grading_fields_still_read_fine(env, world, scoring):
    inv = finish_interview(env, world)
    detail = env.client.get(f"{BASE}/{world.template['id']}/results/{inv['id']}", headers=world.hr).json()
    assert detail["report"]["grading"]["low_grader_agreement"] is False
    assert detail["report"]["grading"]["grader_spread"] is None


def test_bad_grader_numbers_are_refused(env, world, scoring):
    invite(env, world.hr, world.template["id"], "ada@x.dev")
    inv = env.db.one("ai_interview_invites", template_id=world.template["id"])
    assert start(env, world.ch, inv["id"]).status_code == 200
    assert report(env, room_of(env, inv["id"]), grader_spread=-5).status_code == 422
    assert report(env, room_of(env, inv["id"]), grader_runs=0).status_code == 422


# ── coverage and confidence in the API, and what each side may see ──

def get_company_view(env, w):
    return env.client.get(f"/company/jobs/{w.job['id']}/applicants/{w.app['id']}", headers=w.hr)


def get_candidate_view(env, w):
    return env.client.get(f"/candidate/jobs/applications/{w.app['id']}", headers=w.ch)


def test_company_sees_coverage_interview_source_and_integrity_count(env, world, scoring):
    inv = finish_interview(env, world, overall_score=82)
    room = room_of(env, inv["id"])
    for kind in ("tab_hidden", "multiple_faces"):
        env.db.add("ai_voice_interview_integrity_events", room_id=room, student_id="stu-1", kind=kind)
    from app.services.candidate import application_scoring_service as svc
    import asyncio
    asyncio.run(svc.run_scoring_for_application(world.app["id"], rescore=True))      # picks up the flags
    r = get_company_view(env, world)
    assert r.status_code == 200, r.text
    body = r.json()
    # resume 40, github 20, leetcode 20, interview 20 are weighted; assessment (0) is not.
    assert body["scoring_meta"]["coverage"] == 1.0
    meta = body["scoring_meta"]["interview"]
    assert meta["source"] == "company_interview" and meta["score"] == 82 and meta["integrity_flag_count"] == 2
    assert body["analysis_json"]["scoring_meta"] == body["scoring_meta"]
    assert body["analysis_json"]["dimensions"]["interview"]["score"] == 82
    assert body["weighted_composite"] == 70.4                      # integrity flags changed nothing


def test_coverage_drops_when_there_is_no_interview(env, world, scoring):
    from app.services.candidate import application_scoring_service as svc
    import asyncio
    asyncio.run(svc.run_scoring_for_application(world.app["id"], rescore=True))
    body = get_company_view(env, world).json()
    assert body["scoring_meta"] == {"coverage": 0.8, "interview": None, "assessment": None}
    assert body["weighted_composite"] == round((80 * 40 + 60 * 20 + 50 * 20) / 80, 2)


def test_the_candidate_never_sees_the_company_interviews_details(env, world, scoring):
    inv = finish_interview(env, world, overall_score=82)
    room = room_of(env, inv["id"])
    env.db.add("ai_voice_interview_integrity_events", room_id=room, student_id="stu-1", kind="tab_hidden")
    from app.services.candidate import application_scoring_service as svc
    import asyncio
    asyncio.run(svc.run_scoring_for_application(world.app["id"], rescore=True))
    r = get_candidate_view(env, world)
    assert r.status_code == 200, r.text
    body = r.json()
    interview = body["analysis_json"]["dimensions"]["interview"]
    assert interview["score"] is None and "hiring team only" in interview["rationale"]
    text = str(body)
    assert "integrity" not in text and "competency_scores" not in text and "System design" not in text
    assert body["scoring_meta"] == {"coverage": 1.0, "interview": {"source": "company_interview"}, "assessment": None}
    # The company's copy is the full one, and the stored row was not altered by the candidate's read.
    assert get_company_view(env, world).json()["analysis_json"]["dimensions"]["interview"]["score"] == 82


def test_candidate_facing_generators_never_receive_company_interview_details(env, world, scoring, monkeypatch):
    finish_interview(env, world, overall_score=82)
    import app.routers.candidate.jobs as cand_jobs
    seen = {}

    async def fake_plan(**kw):
        seen.update(kw)
        raise RuntimeError("stop here")                  # the 502 is fine: only the input matters
    monkeypatch.setattr(cand_jobs, "generate_prep_plan", fake_plan)
    env.client.get(f"/candidate/jobs/applications/{world.app['id']}/prep-plan?refresh=true", headers=world.ch)
    interview = seen["analysis_json"]["dimensions"]["interview"]
    assert interview["score"] is None and "integrity" not in str(seen["analysis_json"])



# ── integrity is shown to the company, never scored ─────────────────

def test_integrity_events_never_change_the_interview_score_or_the_composite(env, world, scoring):
    import asyncio
    from app.services.candidate import application_scoring_service as svc
    inv = finish_interview(env, world, overall_score=82)
    room = room_of(env, inv["id"])
    asyncio.run(svc.run_scoring_for_application(world.app["id"], rescore=True))
    import copy
    clean = copy.deepcopy(analysis(env, world))        # a snapshot: the fake DB hands out its own row
    for kind in ("tab_hidden", "window_blur", "camera_lost", "mic_lost", "no_face", "multiple_faces",
                 "camera_blocked") * 4:
        env.db.add("ai_voice_interview_integrity_events", room_id=room, student_id="stu-1", kind=kind)
    env.db.one("ai_interview_invites", id=inv["id"]).update({"integrity_review": "confirmed"})
    asyncio.run(svc.run_scoring_for_application(world.app["id"], rescore=True))
    flagged = analysis(env, world)
    assert flagged["weighted_composite"] == clean["weighted_composite"] == 70.4
    assert flagged["analysis_json"]["dimensions"]["interview"]["score"] == 82
    assert flagged["placement_probability"] == clean["placement_probability"]
    # What changes is only the information shown to the hiring team.
    meta = flagged["analysis_json"]["scoring_meta"]["interview"]
    assert meta["integrity_flag_count"] == 28 and meta["integrity_review"] == "confirmed"   # 7 kinds x 4
    assert clean["analysis_json"]["scoring_meta"]["interview"]["integrity_flag_count"] == 0
