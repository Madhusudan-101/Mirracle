"""Unit tests for evidence-anchored grading (pure: no model, no network).

Run from ai-interviewer/:  python -m pytest tests
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from grading import anchor_scores, evidence_supported  # noqa: E402

TRANSCRIPT = (
    "Q1: How would you design a URL shortener?\n"
    "A1: I would hash the long URL, store it in a key value store, and shard the keys by hash prefix.\n\n"
    "Q2: How do you handle overfitting?\n"
    "A2: Honestly I mostly add dropout and use early stopping on a validation set."
)


@pytest.mark.parametrize("quote", [
    "shard the keys by hash prefix",                                     # verbatim
    "SHARD   the keys, by hash-prefix!",                                 # case, spaces, punctuation
    '"I would hash the long URL"',                                       # wrapped in quote marks
    "I would hash the long URL and store it in a key value store",       # one small slip (dropped comma word)
    "add dropout ... use early stopping on a validation set",            # stitched from two real pieces
])
def test_quotes_found_in_the_transcript_are_supported(quote):
    assert evidence_supported(quote, TRANSCRIPT)


@pytest.mark.parametrize("quote", [
    "",                                                                  # empty
    "   ",
    "hash",                                                              # too short to prove anything
    "I would use consistent hashing with virtual nodes",                 # not said
    "add dropout ... I tuned the learning rate with Bayesian search",    # one piece invented
    "The candidate showed strong system design depth",                   # a paraphrase, not a quote
])
def test_missing_or_invented_quotes_are_not_supported(quote):
    assert not evidence_supported(quote, TRANSCRIPT)


def test_threshold_controls_how_close_a_near_quote_must_be():
    near = "I would hash the long URL and keep it in a key value store"   # "keep" instead of "store"
    assert evidence_supported(near, TRANSCRIPT, threshold=0.8)
    assert not evidence_supported(near, TRANSCRIPT, threshold=1.0)


def test_anchor_scores_drops_every_unsupported_score_and_keeps_the_rest():
    graded = {
        "overall_score": 7, "overall_evidence": "shard the keys by hash prefix",
        "technical_score": 8, "technical_evidence": "uses consistent hashing everywhere",   # invented
        "communication_score": 6, "communication_evidence": "",                              # empty
        "per_question": [
            {"question": "q1", "score": 7, "evidence": "store it in a key value store"},
            {"question": "q2", "score": 9, "evidence": ""},
            {"question": "q3", "score": None, "evidence": ""},
        ],
        "competency_scores": [
            {"name": "System design", "score": 8, "evidence": "hash the long URL"},
            {"name": "ML", "score": 9, "evidence": "trained a transformer from scratch"},
        ],
        "strengths": ["clear"],
    }
    out, dropped = anchor_scores(graded, TRANSCRIPT)
    assert (out["overall_score"], out["technical_score"], out["communication_score"]) == (7, None, None)
    assert [q["score"] for q in out["per_question"]] == [7, None, None]
    assert [c["score"] for c in out["competency_scores"]] == [8, None]
    assert dropped == ["technical", "communication", "question 2", "competency ML"]
    assert out["strengths"] == ["clear"] and graded["technical_score"] == 8      # input untouched


# ── several runs, one result ────────────────────────────────────────
from grading import aggregate_runs, grader_runs, median_score, spread_threshold  # noqa: E402


def run(overall=None, tech=None, comm=None, comps=(), dropped=()):
    return {"overall": overall, "technical": tech, "communication": comm, "dropped": list(dropped),
            "competencies": [{"name": n, "score": s, "weight": w, "evidence": f"{n} {s}"} for n, w, s in comps]}


def comps(a, b):
    return [("System design", 60, a), ("Communication", 40, b)]


def test_median_ignores_runs_that_did_not_score():
    assert median_score([60, 80, 70]) == 70.0
    assert median_score([60, None, 80]) == 70.0              # even count: the two that exist
    assert median_score([None, None]) is None and median_score([]) is None
    assert median_score([55]) == 55.0


def test_each_competency_uses_its_median_and_the_overall_comes_from_the_medians():
    runs = [run(comps=comps(60, 90)), run(comps=comps(80, 40)), run(comps=comps(70, 70))]
    agg = aggregate_runs(runs, has_competencies=True)
    assert [(c["name"], c["score"], c["weight"]) for c in agg["competencies"]] == [
        ("System design", 70.0, 60), ("Communication", 70.0, 40)]
    assert agg["overall"] == 70.0                            # weighted_overall of the medians
    # Per-run overalls: 72, 64, 70 -> spread 8, so the runs agree well enough.
    assert agg["run_overalls"] == [72.0, 64.0, 70.0]
    assert agg["grader_spread"] == 8.0 and agg["grader_runs"] == 3 and agg["low_grader_agreement"] is False
    assert [c["evidence"] for c in agg["competencies"]] == ["System design 70", "Communication 70"]


def test_large_disagreement_between_runs_sets_the_flag(monkeypatch):
    runs = [run(comps=comps(90, 90)), run(comps=comps(50, 50)), run(comps=comps(70, 70))]
    agg = aggregate_runs(runs, has_competencies=True)
    assert agg["grader_spread"] == 40.0 and agg["low_grader_agreement"] is True
    just_over = [run(comps=comps(80, 80)), run(comps=comps(64, 64))]
    assert aggregate_runs(just_over, True)["low_grader_agreement"] is True          # 16 > 15
    exactly = [run(comps=comps(80, 80)), run(comps=comps(65, 65))]
    assert aggregate_runs(exactly, True)["low_grader_agreement"] is False           # 15 is not > 15
    monkeypatch.setenv("GRADER_SPREAD_THRESHOLD", "5")
    assert aggregate_runs(exactly, True)["low_grader_agreement"] is True


def test_a_competency_dropped_in_some_runs_uses_the_runs_that_kept_it():
    runs = [run(comps=comps(None, 80), dropped=["competency System design"]),
            run(comps=comps(70, 80)), run(comps=comps(90, 80))]
    agg = aggregate_runs(runs, True)
    assert agg["competencies"][0]["score"] == 80.0 and agg["not_assessed"] == []
    runs = [run(comps=comps(None, 80), dropped=["competency System design"]) for _ in range(3)]
    agg = aggregate_runs(runs, True)
    assert agg["competencies"][0]["score"] is None and agg["overall"] == 80.0       # skipped, not zero
    assert agg["not_assessed"] == ["competency System design"]


def test_without_a_rubric_the_models_overall_is_the_median():
    runs = [run(overall=60, tech=50, comm=70), run(overall=90, tech=80, comm=70), run(overall=70, tech=60, comm=None)]
    agg = aggregate_runs(runs, has_competencies=False)
    assert (agg["overall"], agg["technical"], agg["communication"]) == (70.0, 60.0, 70.0)
    assert agg["grader_spread"] == 30.0 and agg["low_grader_agreement"] is True and agg["competencies"] == []


def test_a_single_run_has_no_spread_and_no_flag():
    agg = aggregate_runs([run(overall=80, comps=comps(80, 80))], True)
    assert agg["grader_spread"] is None and agg["grader_runs"] == 1 and agg["low_grader_agreement"] is False
    assert agg["overall"] == 80.0
    with pytest.raises(ValueError):
        aggregate_runs([], True)


def test_run_count_and_threshold_come_from_the_environment(monkeypatch):
    monkeypatch.delenv("GRADER_RUNS", raising=False)
    assert grader_runs() == 3 and spread_threshold() == 15.0
    for raw, want in (("1", 1), ("5", 5), ("9", 5), ("0", 1), ("many", 3)):
        monkeypatch.setenv("GRADER_RUNS", raw)
        assert grader_runs() == want
