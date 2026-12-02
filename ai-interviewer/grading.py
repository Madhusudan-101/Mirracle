# grading.py
# Pure helpers for grading an interview (no model, no network), so they can be unit tested.
#
# Evidence anchoring: every score the grader returns must carry a verbatim quote from the
# transcript. A score whose quote is empty or cannot be found in the transcript is dropped
# (None, shown as "Not Assessed") instead of being trusted.
from __future__ import annotations

import os
import re
from difflib import SequenceMatcher
from typing import Any, Dict, List, Optional, Tuple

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
