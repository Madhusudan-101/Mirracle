# grading.py
# Pure helpers for grading an interview (no model, no network), so they can be unit tested.
#
# Evidence anchoring: every score the grader returns must carry a verbatim quote from the
# transcript. A score whose quote is empty or cannot be found in the transcript is dropped
# (None, shown as "Not Assessed") instead of being trusted.
#
# Noise reduction: the grading call runs several times and the runs are combined with a
# median per score (aggregate_runs), so one unlucky answer from the model moves nothing.
from __future__ import annotations

import os
import re
import statistics
from difflib import SequenceMatcher
from typing import Any, Dict, List, Optional, Tuple

from plans import weighted_overall

# A quote must have at least this many words to count as evidence: "yes" or "hash map"
# appear in almost any transcript and prove nothing.
MIN_EVIDENCE_WORDS = 3


def match_threshold() -> float:
    """Similarity (0-1) a quote needs against some stretch of the transcript. Exact
    substrings always pass; this allows small slips (a dropped word, a typo)."""
    try:
        return max(0.5, min(1.0, float(os.getenv("EVIDENCE_MATCH_THRESHOLD", "0.85"))))
    except ValueError:
        return 0.85


def _words(text: str) -> List[str]:
    """Lower case, punctuation and quote marks removed, whitespace collapsed."""
    return re.sub(r"[^\w]+", " ", (text or "").lower()).split()


def _fragment_found(fragment: List[str], transcript: List[str], threshold: float) -> bool:
    n = len(fragment)
    if n > len(transcript):
        return SequenceMatcher(None, fragment, transcript, autojunk=False).ratio() >= threshold
    joined = " " + " ".join(transcript) + " "
    if " " + " ".join(fragment) + " " in joined:            # verbatim (after normalisation)
        return True
    wanted = set(fragment)
    floor = threshold * n * 0.8                             # cheap filter before the real comparison
    for size in {max(1, n - 1), n, n + 1}:
        for i in range(0, len(transcript) - size + 1):
            window = transcript[i:i + size]
            if sum(1 for w in window if w in wanted) < floor:
                continue
            if SequenceMatcher(None, fragment, window, autojunk=False).ratio() >= threshold:
                return True
    return False


def evidence_supported(quote: Optional[str], transcript: str, threshold: Optional[float] = None) -> bool:
    """True when `quote` appears in `transcript`, ignoring case, punctuation and whitespace,
    with a fuzzy allowance (see match_threshold). A quote stitched from pieces with "..."
    passes only if every piece of MIN_EVIDENCE_WORDS or more words is found."""
    threshold = match_threshold() if threshold is None else threshold
    if not quote or not quote.strip():
        return False
    pieces = [_words(p) for p in re.split(r"\.\.\.|…", quote)]
    pieces = [p for p in pieces if len(p) >= MIN_EVIDENCE_WORDS]
    if not pieces:
        return False
    words = _words(transcript)
    return all(_fragment_found(p, words, threshold) for p in pieces)


def _check(score: Any, quote: Any, transcript: str, label: str, dropped: List[str]) -> Any:
    if score is None:
        return None
    if evidence_supported(quote if isinstance(quote, str) else None, transcript):
        return score
    dropped.append(label)
    return None


def anchor_scores(graded: Dict[str, Any], transcript: str) -> Tuple[Dict[str, Any], List[str]]:
    """Apply evidence anchoring to one structured grading (a plain dict, as returned by
    InterviewScores.model_dump()). Returns (a copy with unsupported scores set to None,
    labels of the scores that were dropped)."""
    out = dict(graded)
    dropped: List[str] = []
    for key in ("overall", "technical", "communication"):
        out[f"{key}_score"] = _check(graded.get(f"{key}_score"), graded.get(f"{key}_evidence"),
                                     transcript, key, dropped)
    out["per_question"] = [
        {**q, "score": _check(q.get("score"), q.get("evidence"), transcript, f"question {i + 1}", dropped)}
        for i, q in enumerate(graded.get("per_question") or [])
    ]
    out["competency_scores"] = [
        {**c, "score": _check(c.get("score"), c.get("evidence"), transcript,
                              f"competency {c.get('name') or i + 1}", dropped)}
        for i, c in enumerate(graded.get("competency_scores") or [])
    ]
    return out, dropped


# ── Several grading runs, one result ────────────────────────────────

def grader_runs() -> int:
    """How many times the structured grading call runs (GRADER_RUNS, default 3, 1-5)."""
    try:
        return max(1, min(5, int(os.getenv("GRADER_RUNS", "3"))))
    except ValueError:
        return 3


def spread_threshold() -> float:
    """Overall-score spread (points, 0-100) above which the runs are said to disagree."""
    try:
        return max(0.0, float(os.getenv("GRADER_SPREAD_THRESHOLD", "15")))
    except ValueError:
        return 15.0


def median_score(values: List[Optional[float]]) -> Optional[float]:
    """Median of the scores that exist (None = not assessed in that run); None if none do."""
    present = [float(v) for v in values if v is not None]
    return round(statistics.median(present), 1) if present else None


def _nearest(values: List[Optional[float]], target: Optional[float]) -> Optional[int]:
    """Index of the run whose score is closest to `target` (first on ties); None if all are None."""
    if target is None:
        return None
    best = None
    for i, v in enumerate(values):
        if v is not None and (best is None or abs(v - target) < abs(values[best] - target)):
            best = i
    return best


def aggregate_runs(runs: List[Dict[str, Any]], has_competencies: bool) -> Dict[str, Any]:
    """Combine the successful grading runs into one result.

    Each run is a dict (already anchored and on the 0-100 scale):
      {"overall": float|None, "technical": float|None, "communication": float|None,
       "competencies": [{"name", "score", "weight", "evidence"}, ...] (rubric order),
       "dropped": [labels of scores removed for lack of evidence]}
    Per competency (and per headline score) the MEDIAN of the runs that scored it is used. When
    there is a rubric, the overall is the weighted average of those medians (plans.weighted_overall),
    otherwise the median of the runs' own overall. Returns:
      overall, technical, communication, competencies, grader_spread, grader_runs,
      low_grader_agreement, run_overalls, representative (index of the run closest to the final
      overall, which supplies the free-text parts), not_assessed.
    """
    if not runs:
        raise ValueError("aggregate_runs needs at least one run")
    competencies: List[Dict[str, Any]] = []
    if has_competencies:
        for i, base in enumerate(runs[0]["competencies"]):
            scores = [r["competencies"][i]["score"] for r in runs]
            med = median_score(scores)
            pick = _nearest(scores, med)
            competencies.append({
                "name": base["name"], "weight": base["weight"], "score": med,
                "evidence": runs[pick]["competencies"][i]["evidence"] if pick is not None else "",
            })

    run_overalls = [
        (weighted_overall(r["competencies"]) if has_competencies else r.get("overall")) for r in runs
    ]
    # With a rubric the overall is the weighted average of the medians. If nothing was scored per
    # competency (or there is no rubric) it is the median of the model's own overall scores.
    overall = weighted_overall(competencies) if has_competencies else None
    if overall is None:
        overall = median_score([r.get("overall") for r in runs])
    present = [v for v in run_overalls if v is not None]
    spread = round(max(present) - min(present), 1) if len(present) >= 2 else None
    pick = _nearest(run_overalls, overall)
    final = {"overall": overall,
             "technical": median_score([r.get("technical") for r in runs]),
             "communication": median_score([r.get("communication") for r in runs])}
    rep = runs[pick if pick is not None else 0]

    not_assessed: List[str] = []
    for label in dict.fromkeys(l for r in runs for l in r.get("dropped", [])):
        if label in final and final[label] is None:
            not_assessed.append(label)
        elif label.startswith("competency "):
            name = label[len("competency "):]
            if any(c["name"] == name and c["score"] is None for c in competencies):
                not_assessed.append(label)
        elif label.startswith("question ") and label in rep.get("dropped", []):
            not_assessed.append(label)
    return {
        **{k: v for k, v in final.items()},
        "competencies": competencies,
        "run_overalls": run_overalls,
        "grader_spread": spread,
        "grader_runs": len(runs),
        "low_grader_agreement": spread is not None and spread > spread_threshold(),
        "representative": pick if pick is not None else 0,
        "not_assessed": not_assessed,
    }
