"""
Assessment Signal - assessment_signal.py
----------------------------------------
The OA (online assessment) score for an application, ready to be used as
dimensions.assessment.

An application has at most one attempt (oa_attempts.application_id is unique).
Only a submitted attempt counts: an in-progress one, a never-started one, or a
submitted one whose max_score is 0 all return None (dimensions.assessment is
then unavailable, exactly as before this file existed).

The score is the simple percentage: round(100 * score / max_score). Both
numbers come from the OA finalizer in routers/candidate/assessment.py
(MCQs auto-graded against correct_option, coding questions scored by the best
graded submission); they are never the candidate's or the LLM's to choose.

Integrity counters (tab_switches, fullscreen_exits, paste_events, and the
no-face / multi-face snapshot counts) are returned alongside the score for the
company to see. They never change the score, mirroring how the company AI
interview signal handles integrity events.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, Optional

from postgrest.exceptions import APIError

from ...deps import db_client

logger = logging.getLogger(__name__)

SOURCE = "online_assessment"


def _rows(res: Any) -> list[dict]:
    return getattr(res, "data", None) or []


def get_assessment_signal(application_id: str) -> Optional[Dict[str, Any]]:
    """The candidate's submitted OA attempt for this application, as a scoring
    signal, or None when no usable attempt exists. Never raises: a lookup
    failure means "no signal" (dimensions.assessment stays unavailable).

    Returns: {
        "score":           int 0-100,
        "source":          "online_assessment",
        "raw_score":       numeric (points earned),
        "max_score":       int (points possible),
        "integrity":       {tab_switches, fullscreen_exits, paste_events,
                            snapshots_no_face, snapshots_multi_face},
        "submitted_at":    str (ISO timestamp),
    }
    """
    try:
        rows = _rows(
            db_client.table("oa_attempts")
            .select(
                "id, status, score, max_score, submitted_at, "
                "tab_switches, fullscreen_exits, paste_events, "
                "snapshots_no_face, snapshots_multi_face"
            )
            .eq("application_id", application_id)
            .limit(1)
            .execute()
        )
    except APIError as exc:
        logger.warning("OA attempt lookup failed for application %s: %s", application_id, exc)
        return None

    if not rows:
        return None
    row = rows[0]
    if row.get("status") != "submitted":
        return None
    raw = row.get("score")
    max_score = row.get("max_score")
    if raw is None or not max_score or int(max_score) <= 0:
        return None
    try:
        percent = int(round(100.0 * float(raw) / float(max_score)))
    except (TypeError, ValueError, ZeroDivisionError):
        return None
    percent = max(0, min(100, percent))
    return {
        "score": percent,
        "source": SOURCE,
        "raw_score": float(raw),
        "max_score": int(max_score),
        "integrity": {
            "tab_switches": int(row.get("tab_switches") or 0),
            "fullscreen_exits": int(row.get("fullscreen_exits") or 0),
            "paste_events": int(row.get("paste_events") or 0),
            "snapshots_no_face": int(row.get("snapshots_no_face") or 0),
            "snapshots_multi_face": int(row.get("snapshots_multi_face") or 0),
        },
        "submitted_at": str(row.get("submitted_at") or ""),
    }
