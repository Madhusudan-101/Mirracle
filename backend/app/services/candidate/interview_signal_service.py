"""
Practice Interview Signal — interview_signal_service.py
──────────────────────────────────────────────────────
Turns a student's AI Interview Studio PRACTICE history into ONE
recency-weighted signal that the job-scoring engine uses for
dimensions.interview.

Source tables (db/ai_voice_interview_migration.sql,
db/ai_interview_hiring_migration.sql):
  * public.ai_voice_interview_reports  — the graded result the voice agent
    posts (overall_score is 0-100, clamped on ingest; partial = the interview
    ended early).
  * public.ai_voice_interview_sessions — one row per started interview
    (status started / completed / abandoned), used for the completion rate.

IMPORTANT — this is PRACTICE data only. Only the three self-serve practice
tracks (domain ai_ml / web_dev / dsa) are read. Company-run interviews
(domain 'custom', tied to an invite) are excluded on purpose: they belong to
the hiring team that ran them (the candidate cannot even see those reports),
so they must never feed another company's score. The resulting signal is the
candidate's general practice performance, NOT interview evidence gathered by
the company reading the score, and must not be presented as such.

(The older public.ai_interview_sessions table from job_drives_migration.sql
is not written by anything, which is why this used to always return None.)

This is deliberately NOT best-of-N (which rewards a single lucky attempt)
and NOT a flat lifetime average (which lets a weak early run drag a since-
improved student down forever). It is an exponential recency-decay mean:
the most recent session dominates, older ones fade.

PeerMeet data is never touched here — those sessions live in a different
table and are excluded from scoring by spec.
"""

from __future__ import annotations

import logging
import statistics
from typing import List, Optional

from postgrest.exceptions import APIError

from ...deps import db_client

logger = logging.getLogger(__name__)

# Practice tracks only. Keep in sync with DOMAIN_LABELS in
# routers/candidate/ai_interview.py ('custom' = company interview, excluded).
PRACTICE_DOMAINS = ("ai_ml", "web_dev", "dsa")

# weight = _DECAY ** rank, rank 0 = most recent completed session.
_DECAY = 0.85
# Variance is measured over at most this many of the most recent sessions.
_VARIANCE_WINDOW = 6
_LEVELS = ("low", "medium", "high")


def _downgrade(level: str, steps: int = 1) -> str:
    idx = max(0, _LEVELS.index(level) - steps)
    return _LEVELS[idx]


def get_mock_interview_signal(student_id: str) -> Optional[dict]:
    """Recency-weighted average over the student's completed (non-partial),
    scored PRACTICE interview reports. Returns None when there are none — the
    interview dimension is then unavailable for scoring.

    Confidence is derived from three statistics, never the LLM's own
    self-reported confidence:
      * sample size      — more completed sessions ⇒ more confidence
      * score variance   — tight clustering ⇒ high even with few attempts;
                           wide swings ⇒ low even with many
      * completion rate  — abandoning most sessions ⇒ a confidence penalty
                           even if the completed ones scored well

    Returns: {"score": int (0-100, the reports' overall_score scale),
              "confidence": "low"|"medium"|"high",
              "attempts_counted": int, "most_recent_at": str,
              "source": "practice_average"}
    """
    try:
        reports = (
            db_client.table("ai_voice_interview_reports")
            .select("domain, partial, overall_score, created_at")
            .eq("student_id", student_id)
            .in_("domain", list(PRACTICE_DOMAINS))
            .order("created_at", desc=True)
            .execute()
        ).data or []
    except APIError as exc:
        logger.warning("Could not load ai_voice_interview_reports for %s: %s", student_id, exc)
        return None

    # Belt and braces on top of the query filter: practice tracks only.
    reports = [r for r in reports if r.get("domain") in PRACTICE_DOMAINS]
    scored = [r for r in reports if not r.get("partial") and r.get("overall_score") is not None]
    if not scored:
        return None

    # scored is already newest-first from the ORDER BY.
    scores: List[float] = [float(r["overall_score"]) for r in scored]
    weights = [_DECAY ** i for i in range(len(scores))]
    weighted_mean = sum(w * s for w, s in zip(weights, scores)) / sum(weights)

    window = scores[:_VARIANCE_WINDOW]
    stdev = statistics.pstdev(window) if len(window) >= 2 else None

    # Base bucket from variance.
    if stdev is None:
        confidence = "low"          # a single data point — no spread to trust
    elif stdev < 8:
        confidence = "high"
    elif stdev < 18:
        confidence = "medium"
    else:
        confidence = "low"

    # Minimum-sample-size floor: fewer than 2 completed sessions can never
    # be "high" regardless of (absent) variance.
    if len(scores) < 2 and confidence == "high":
        confidence = "medium"

    # Completion-rate penalty — a student who abandons most sessions is a
    # less reliable signal even if the finished ones scored well.
    completion_rate = _practice_completion_rate(student_id)
    if completion_rate is not None and completion_rate < 0.5:
        confidence = _downgrade(confidence, 1)

    return {
        "score": int(round(weighted_mean)),
        "confidence": confidence,
        "attempts_counted": len(scores),
        "most_recent_at": str(scored[0]["created_at"]),
        "source": "practice_average",
    }


def _practice_completion_rate(student_id: str) -> Optional[float]:
    """completed / (completed + abandoned) over the student's practice
    sessions. Sessions still 'started' are in progress (or not yet swept by
    the maintenance job) and are left out. None when there is nothing to
    measure or the lookup fails — the penalty is then simply not applied."""
    try:
        rows = (
            db_client.table("ai_voice_interview_sessions")
            .select("status, domain")
            .eq("student_id", student_id)
            .in_("domain", list(PRACTICE_DOMAINS))
            .execute()
        ).data or []
    except APIError as exc:
        logger.warning("Could not load ai_voice_interview_sessions for %s: %s", student_id, exc)
        return None
    finished = [r for r in rows if r.get("domain") in PRACTICE_DOMAINS
                and r.get("status") in ("completed", "abandoned")]
    if not finished:
        return None
    return sum(1 for r in finished if r["status"] == "completed") / len(finished)
