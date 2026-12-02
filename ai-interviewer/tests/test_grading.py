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
