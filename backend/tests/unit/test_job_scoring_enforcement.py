"""Unit: job scoring decides data availability in code, overrides whatever the model says about
unavailable dimensions, recomputes the composite on the server and validates the model output strictly."""
import asyncio
import json
from types import SimpleNamespace

import pytest

from app.services.candidate import job_scoring_agent as A

W = dict(resume_weight=40, github_weight=20, leetcode_weight=20, interview_weight=10, assessment_weight=10)
PORTFOLIO_ALL = {"github": {"login": "c"}, "leetcode": {"total_solved": 120}, "codeforces": None}
SIGNAL = {"score": 70, "confidence": "medium", "attempts_counted": 3, "most_recent_at": "2026-11-30", "source": "practice_average"}


def model_json(resume=80, github=60, leetcode=50, interview=99, assessment=99, probability=72, **extra):
    """What a stand-in model returns. Note interview/assessment get numbers even with no data."""
    d = lambda v: {"score": v, "rationale": "r", "evidence": ["e"]}
    out = {
        "dimensions": {"resume": d(resume), "github": d(github), "leetcode": d(leetcode),
                       "interview": d(interview), "assessment": d(assessment)},
        "skills_match": {"matched": ["python"], "missing": [], "coverage_pct": 100},
        "placement_probability": probability,
        "recruiter_verdict": {"label": "Fit", "summary": "ok", "recommendation": "consider"},
    }
    out.update(extra)
    return json.dumps(out)


# ── availability is decided from the data ──────────────────────────

def test_availability_comes_from_the_inputs():
    av = A.available_dimensions(resume_text="Python dev", portfolio_metrics=PORTFOLIO_ALL, mock_interview_signal=None)
    assert av == {"resume": True, "github": True, "leetcode": True, "interview": False, "assessment": False}

    av = A.available_dimensions(resume_text="  ", portfolio_metrics={"github": None, "leetcode": None,
                                                                    "codeforces": {"rating": 1500}},
                                mock_interview_signal=SIGNAL)
    assert av == {"resume": False, "github": False, "leetcode": True, "interview": True, "assessment": False}

    # A FormattedMetrics object works the same as its stored JSON.
    from app.services.candidate.formatter import FormattedMetrics
    av = A.available_dimensions(resume_text="x", portfolio_metrics=FormattedMetrics(), mock_interview_signal=None)
    assert av["github"] is False and av["leetcode"] is False


# ── enforcement after the model answers ────────────────────────────

def test_unavailable_dimension_is_excluded_even_if_the_model_scored_it():
    av = A.available_dimensions(resume_text="Python dev", portfolio_metrics={"github": None, "leetcode": {"x": 1}},
                                mock_interview_signal=None)
    result = A.parse_scoring_output(model_json(github=95), av)        # model invents a GitHub score
    out = A.finalize_scoring(result, W, av)
    dims = out.result.dimensions
    assert dims.github.score is None and dims.interview.score is None and dims.assessment.score is None
    assert dims.github.evidence == [] and "No data" in dims.github.rationale
    assert out.unavailable_dimensions == ["github", "interview", "assessment"]
    # Composite uses resume (40) + leetcode (20) only: (80*40 + 50*20) / 60
    assert out.weighted_composite == pytest.approx(70.0)
    # The stored JSON carries the enforced nulls, not the model's numbers.
    dumped = out.result.model_dump(mode="json")["dimensions"]
    assert dumped["github"]["score"] is None and dumped["assessment"]["score"] is None


def test_weights_are_renormalized_over_available_dimensions_five_dims_two_empty():
    av = {"resume": True, "github": True, "leetcode": True, "interview": False, "assessment": False}
    result = A.parse_scoring_output(model_json(resume=80, github=60, leetcode=50), av)
    out = A.finalize_scoring(result, W, av)
    # 40/20/20 of the original 100 renormalize to 50/25/25.
    expected = 80 * 0.50 + 60 * 0.25 + 50 * 0.25
    assert out.weighted_composite == pytest.approx(expected) == pytest.approx(67.5)
    assert out.weight_coverage_pct == 80.0

    # Another shape: GitHub and LeetCode empty, the other three available (assessment data present).
    av = {"resume": True, "github": False, "leetcode": False, "interview": True, "assessment": True}
    result = A.parse_scoring_output(model_json(resume=90, interview=60, assessment=30), av)
    out = A.finalize_scoring(result, W, av)
    # resume 40, interview 10, assessment 10 -> 66.67% / 16.67% / 16.67%
    assert out.weighted_composite == pytest.approx((90 * 40 + 60 * 10 + 30 * 10) / 60, abs=0.01)
    assert out.weight_coverage_pct == 60.0
    assert out.unavailable_dimensions == ["github", "leetcode"]


def test_weight_coverage_values():
    all_on = dict.fromkeys(A._DIMENSIONS, True)
    assert A.weight_coverage(W, all_on) == 100.0
    assert A.weight_coverage(W, {**all_on, "interview": False, "assessment": False}) == 80.0
    assert A.weight_coverage(W, {**all_on, "github": False, "interview": False, "assessment": False}) == 60.0
    assert A.weight_coverage(W, dict.fromkeys(A._DIMENSIONS, False)) == 0.0
    assert A.weight_coverage(dict.fromkeys(W, 0), all_on) == 0.0


def test_interview_rationale_is_labelled_as_practice_only():
    av = {"resume": True, "github": True, "leetcode": True, "interview": True, "assessment": False}
    out = A.finalize_scoring(A.parse_scoring_output(model_json(interview=70), av), W, av)
    assert out.result.dimensions.interview.score == 70
    assert out.result.dimensions.interview.rationale.startswith("Practice AI interviews only")
    again = A.finalize_scoring(out.result, W, av)                       # idempotent
    assert again.result.dimensions.interview.rationale.count("Practice AI interviews only") == 1


# ── strict validation ──────────────────────────────────────────────

AV = {"resume": True, "github": True, "leetcode": True, "interview": False, "assessment": False}


@pytest.mark.parametrize("raw", [
    "not json",
    model_json(resume=150),                                             # out of range
    model_json(resume=None),                                            # available dimension unscored
    model_json(recruiter_verdict={"label": "x", "summary": "y", "recommendation": "maybe"}),
    model_json(composite=88.0),                                         # unknown field: the model may not send a composite
    model_json(placement_probability=140),
], ids=["not-json", "score>100", "missing-available-score", "bad-recommendation", "extra-field", "probability>100"])
def test_invalid_output_is_rejected(raw):
    with pytest.raises(A.ScoringValidationError):
        A.parse_scoring_output(raw, AV)


def test_null_is_fine_for_an_unavailable_dimension():
    result = A.parse_scoring_output(model_json(interview=None, assessment=None), AV)
    assert result.dimensions.interview.score is None


def test_fenced_json_is_accepted():
    assert A.parse_scoring_output("```json\n" + model_json() + "\n```", AV).placement_probability == 72


# ── the model call: temperature 0, retry once, deterministic composite ──

class FakeModel:
    def __init__(self, answers):
        self.answers, self.calls = list(answers), []

    async def generate_content(self, *, model, contents, config):
        self.calls.append(SimpleNamespace(model=model, contents=contents, config=config))
        return SimpleNamespace(text=self.answers.pop(0) if len(self.answers) > 1 else self.answers[0])


def _install(monkeypatch, answers):
    fake = FakeModel(answers)
    monkeypatch.setattr(A, "_get_client", lambda: SimpleNamespace(aio=SimpleNamespace(models=fake)))
    return fake


def _score(available, signal=None):
    return asyncio.run(A.score_application(
        resume_text="Python dev", portfolio_metrics=PORTFOLIO_ALL, prior_resume_audit={},
        job={"title": "Backend", "description": "APIs"}, required_skills=["python"], weights=W,
        available=available, mock_interview_signal=signal,
    ))


def test_scoring_call_uses_temperature_zero_and_states_availability(monkeypatch):
    fake = _install(monkeypatch, [model_json()])
    _score(AV, signal=SIGNAL)
    call = fake.calls[0]
    assert call.config.temperature == 0.0
    prompt = "\n".join(call.contents)
    assert "interview: UNAVAILABLE" in prompt and "github: AVAILABLE" in prompt
    assert "INTERVIEW SIGNAL" not in prompt                   # interview unavailable -> signal not sent


def test_invalid_output_is_retried_once_then_succeeds(monkeypatch):
    fake = _install(monkeypatch, ["garbage", model_json()])
    assert _score(AV).placement_probability == 72
    assert len(fake.calls) == 2


def test_invalid_output_twice_raises(monkeypatch):
    fake = _install(monkeypatch, ["garbage", model_json(resume=150)])
    with pytest.raises(A.ScoringValidationError):
        _score(AV)
    assert len(fake.calls) == 2                                # one retry, no more


def test_composite_is_identical_across_four_runs_with_the_same_model_output(monkeypatch):
    _install(monkeypatch, [model_json(resume=83, github=61, leetcode=47, interview=12, assessment=99)])
    outcomes = [A.finalize_scoring(_score(AV), W, AV) for _ in range(4)]
    assert len({o.weighted_composite for o in outcomes}) == 1
    assert len({o.weight_coverage_pct for o in outcomes}) == 1
    assert outcomes[0].weighted_composite == round((83 * 40 + 61 * 20 + 47 * 20) / 80, 2)


# ── the interview number is set in code, never by the model ─────────

COMPANY_SIGNAL = {"score": 82, "source": "company_interview", "competency_scores": [],
                  "integrity_flag_count": 0, "completed_at": "2026-12-01T10:00:00Z"}


def test_model_returned_interview_score_is_overwritten_by_the_signal():
    result = A.parse_scoring_output(model_json(interview=99), {**AV, "interview": True})
    forced = A.force_interview_score(result, COMPANY_SIGNAL)
    assert forced.dimensions.interview.score == 82 and forced.dimensions.interview.source == "company_interview"
    assert forced.dimensions.interview.rationale == "r"                    # the model's text is kept
    assert A.force_interview_score(result, SIGNAL).dimensions.interview.score == 70


def test_without_interview_data_the_score_is_null_whatever_the_model_said():
    result = A.parse_scoring_output(model_json(interview=99), AV)
    assert A.force_interview_score(result, None).dimensions.interview.score is None
    out = A.finalize_scoring(result, W, AV)                                # interview unavailable
    assert out.result.dimensions.interview.score is None


def test_the_model_may_leave_the_interview_empty_when_it_is_available():
    result = A.parse_scoring_output(model_json(interview=None), {**AV, "interview": True})
    assert result.dimensions.interview.score is None                       # no validation error


def test_composite_uses_the_forced_interview_score():
    av = {**AV, "interview": True}
    out = A.finalize_scoring(A.parse_scoring_output(model_json(interview=10), av), W, av,
                             interview_signal=COMPANY_SIGNAL)
    assert out.result.dimensions.interview.score == 82
    assert out.weighted_composite == round((80 * 40 + 60 * 20 + 50 * 20 + 82 * 10) / 90, 2)


def test_score_application_overwrites_the_interview_after_the_model_responds(monkeypatch):
    _install(monkeypatch, [model_json(interview=99)])
    av = {**AV, "interview": True}
    r = asyncio.run(A.score_application(
        resume_text="Python dev", portfolio_metrics=PORTFOLIO_ALL, prior_resume_audit={},
        job={"title": "Backend", "description": "APIs"}, required_skills=["python"], weights=W,
        available=av, mock_interview_signal=COMPANY_SIGNAL))
    assert r.dimensions.interview.score == 82 and r.dimensions.interview.source == "company_interview"
    _install(monkeypatch, [model_json(interview=99)])
    assert _score(AV).dimensions.interview.score is None                   # no interview data


# ── coverage and the candidate-safe view ────────────────────────────
from app.services.candidate import application_scoring_service as SVC  # noqa: E402


def dims(**scores):
    from app.services.candidate.job_scoring_agent import JobScoringDimensions
    return JobScoringDimensions.model_validate({
        d: {"score": scores.get(d), "rationale": "r", "evidence": []} for d in A._DIMENSIONS})


def test_coverage_is_the_share_of_weight_on_scored_dimensions():
    # weights 40/20/20/10/10
    assert A.composite_and_coverage(dims(resume=80, github=60, leetcode=50, interview=70, assessment=40), W).coverage == 1.0
    assert A.composite_and_coverage(dims(resume=80, github=60, leetcode=50), W).coverage == 0.8
    assert A.composite_and_coverage(dims(resume=80), W).coverage == 0.4
    assert A.composite_and_coverage(dims(), W).coverage == 0.0
    assert A.composite_and_coverage(dims(resume=80), dict.fromkeys(W, 0)).coverage == 0.0     # no weight at all
    assert A.composite_and_coverage(dims(resume=80, interview=70), {**W, "interview_weight": 0}).coverage == round(40 / 90, 4)


def test_adding_coverage_does_not_change_the_composite():
    d = dims(resume=83, github=61, leetcode=47)
    assert A.composite_and_coverage(d, W).composite == A.compute_weighted_composite(d, W) == round((83*40 + 61*20 + 47*20) / 80, 2)
    only_unweighted = {**W, "resume_weight": 0, "github_weight": 0, "leetcode_weight": 0}
    d = dims(resume=60, github=80)                                   # the plain-mean fallback is unchanged
    assert A.composite_and_coverage(d, only_unweighted).composite == A.compute_weighted_composite(d, only_unweighted) == 70.0
    assert A.finalize_scoring(A.parse_scoring_output(model_json(), AV), W, AV).coverage == 0.8


COMPANY_ANALYSIS = {
    "dimensions": {"resume": {"score": 80, "rationale": "ok", "evidence": ["e"]},
                   "interview": {"score": 82, "rationale": "From this company's own AI interview. Strong.",
                                 "evidence": ["quote"], "source": "company_interview"}},
    "recruiter_verdict": {"label": "Fit"},
    "scoring_meta": {"coverage": 0.9, "interview": {
        "source": "company_interview", "score": 82, "integrity_flag_count": 3, "integrity_review": "confirmed",
        "competency_scores": [{"name": "X", "score": 80}]}},
}


def test_scoring_meta_describes_the_interview_source():
    company = SVC.build_scoring_meta(0.9, COMPANY_SIGNAL | {"integrity_flag_count": 2, "integrity_review": None})
    assert company["coverage"] == 0.9 and company["interview"]["source"] == "company_interview"
    assert company["interview"]["integrity_flag_count"] == 2 and company["interview"]["score"] == 82
    practice = SVC.build_scoring_meta(0.8, SIGNAL)
    assert practice["interview"] == {"source": "practice_average", "score": 70, "completed_at": "2026-11-30",
                                     "confidence": "medium", "attempts_counted": 3}
    assert SVC.build_scoring_meta(0.4, None) == {"coverage": 0.4, "interview": None, "assessment": None}


def test_candidates_never_see_a_company_interviews_details():
    safe = SVC.candidate_safe_analysis(COMPANY_ANALYSIS)
    assert safe["dimensions"]["interview"]["score"] is None and safe["dimensions"]["interview"]["evidence"] == []
    assert "quote" not in str(safe) and "Strong" not in str(safe) and "integrity" not in str(safe)
    assert safe["scoring_meta"] == {"coverage": 0.9, "interview": {"source": "company_interview"}}
    assert safe["dimensions"]["resume"]["score"] == 80 and safe["recruiter_verdict"] == {"label": "Fit"}
    assert COMPANY_ANALYSIS["dimensions"]["interview"]["score"] == 82           # the stored analysis is untouched


def test_a_candidates_own_practice_data_stays_visible_and_old_analyses_pass_through():
    practice = {"dimensions": {"interview": {"score": 70, "rationale": "Based on 3 sessions", "evidence": [],
                                             "source": "practice_average"}},
                "scoring_meta": {"coverage": 0.8, "interview": {"source": "practice_average", "score": 70,
                                                                "integrity_flag_count": 9}}}
    safe = SVC.candidate_safe_analysis(practice)
    assert safe["dimensions"]["interview"]["score"] == 70 and "integrity_flag_count" not in str(safe)
    legacy = {"dimensions": {"interview": {"score": 55, "rationale": "old"}}, "placement_probability": 70}
    assert SVC.candidate_safe_analysis(legacy) == legacy                          # no source, no meta: unchanged
    assert SVC.candidate_safe_analysis(None) == {}


# ── the assessment number is set in code, never by the model ─────────

ASSESSMENT_SIGNAL = {
    "score": 68, "source": "online_assessment", "raw_score": 68.0, "max_score": 100,
    "integrity": {"tab_switches": 2, "fullscreen_exits": 0, "paste_events": 0,
                  "snapshots_no_face": 1, "snapshots_multi_face": 0},
    "submitted_at": "2026-12-02T10:00:00Z",
}
AV_ASSESS = {**AV, "assessment": True}


def test_model_returned_assessment_score_is_overwritten_by_the_signal():
    result = A.parse_scoring_output(model_json(assessment=99), AV_ASSESS)
    forced = A.force_assessment_score(result, ASSESSMENT_SIGNAL)
    assert forced.dimensions.assessment.score == 68
    assert forced.dimensions.assessment.source == "online_assessment"
    assert forced.dimensions.assessment.rationale == "r"             # model's text kept


def test_without_assessment_data_the_score_is_null_whatever_the_model_said():
    result = A.parse_scoring_output(model_json(assessment=99), AV)   # assessment unavailable
    assert A.force_assessment_score(result, None).dimensions.assessment.score is None
    out = A.finalize_scoring(result, W, AV, assessment_signal=ASSESSMENT_SIGNAL)
    assert out.result.dimensions.assessment.score is None            # available flag is false


def test_the_model_may_leave_the_assessment_empty_when_it_is_available():
    result = A.parse_scoring_output(model_json(assessment=None), AV_ASSESS)
    assert result.dimensions.assessment.score is None                # no validation error


def test_composite_uses_the_forced_assessment_score():
    # weights 40/20/20/10/10 and every dimension scored (assessment 10 now matters).
    av = {**AV_ASSESS, "interview": True}
    model = A.parse_scoring_output(model_json(interview=10, assessment=10), av)
    out = A.finalize_scoring(model, W, av, interview_signal=COMPANY_SIGNAL, assessment_signal=ASSESSMENT_SIGNAL)
    dims = out.result.dimensions
    assert dims.interview.score == 82 and dims.assessment.score == 68
    assert dims.assessment.source == "online_assessment"
    expected = round((80 * 40 + 60 * 20 + 50 * 20 + 82 * 10 + 68 * 10) / 100, 2)
    assert out.weighted_composite == expected
    assert out.coverage == 1.0


def test_available_dimensions_reads_the_assessment_flag():
    av = A.available_dimensions(resume_text="x", portfolio_metrics=None,
                                mock_interview_signal=None, has_assessment_data=False)
    assert av["assessment"] is False
    av = A.available_dimensions(resume_text="x", portfolio_metrics=None,
                                mock_interview_signal=None, has_assessment_data=True)
    assert av["assessment"] is True


def test_scoring_meta_describes_the_assessment():
    meta = SVC.build_scoring_meta(0.9, None, ASSESSMENT_SIGNAL)
    assert meta["assessment"]["source"] == "online_assessment" and meta["assessment"]["score"] == 68
    assert meta["assessment"]["integrity"]["tab_switches"] == 2 and meta["assessment"]["raw_score"] == 68.0
    # Old callers that pass no assessment still work.
    assert SVC.build_scoring_meta(0.5, None)["assessment"] is None
