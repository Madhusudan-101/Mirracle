"""
Company Interview Signal - company_interview_signal.py
-----------------------------------------------------
The interview score a hiring team's own AI interview produced for a candidate
on a specific job, ready to be used as dimensions.interview.

How a report is tied to an application (no extra columns needed):

    ai_voice_interview_reports.room_id
      -> ai_voice_interview_sessions (room_id, invite_id)
      -> ai_interview_invites (template_id, student_id, application_id, status)
      -> ai_interview_templates.job_id

invite.application_id is set when the company invited the candidate from the
job's applicant list. An invite sent by email has no application_id, so the
candidate is matched by student_id instead (applications are unique per
student and job).

Only the job's own company's templates count, only completed invites, and only
full reports (partial = false) with an overall score. Integrity events are
counted and returned for the company to see; they never change the score.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from postgrest.exceptions import APIError

from ...deps import db_client

logger = logging.getLogger(__name__)

SOURCE = "company_interview"


def _rows(res: Any) -> List[dict]:
    return getattr(res, "data", None) or []


def _integrity_count(room_id: str) -> int:
    """Total integrity flags for one interview room, counted the way the company's
    result pages count them."""
    from ...routers.candidate.ai_interview import _summarize_integrity   # one definition of "a flag"
    events = _rows(
        db_client.table("ai_voice_interview_integrity_events").select("kind").eq("room_id", room_id).execute()
    )
    return int(_summarize_integrity(events)["total"])


def get_company_interview_signal(
    student_id: str, job_id: str, application_id: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """The most recent completed company AI interview for this candidate on this job,
    or None when there is none. Never raises: a lookup failure means "no signal".

    Returns: {"score": int 0-100, "source": "company_interview", "competency_scores": [...],
              "integrity_flag_count": int, "integrity_review": str | None,
              "completed_at": str, "room_id": str, "invite_id": str, "template_id": str}
    """
    try:
        job = _rows(db_client.table("jobs").select("id, company_id").eq("id", job_id).limit(1).execute())
        if not job:
            return None
        company_id = job[0]["company_id"]
        templates = [
            t for t in _rows(
                db_client.table("ai_interview_templates").select("id, company_id").eq("job_id", job_id).execute()
            )
            if t.get("company_id") == company_id
        ]
        if not templates:
            return None
        invites = [
            i for i in _rows(
                db_client.table("ai_interview_invites").select("*")
                .in_("template_id", [t["id"] for t in templates]).eq("status", "completed").execute()
            )
            if (application_id and i.get("application_id") == application_id)
            or (i.get("student_id") == student_id and i.get("application_id") in (None, application_id))
        ]
        if not invites:
            return None
        by_invite = {i["id"]: i for i in invites}
        sessions = _rows(
            db_client.table("ai_voice_interview_sessions").select("room_id, invite_id")
            .in_("invite_id", list(by_invite)).execute()
        )
        room_invite = {s["room_id"]: s["invite_id"] for s in sessions}
        for inv in invites:                 # sessions predating invite_id on the session row
            if inv.get("room_id"):
                room_invite.setdefault(inv["room_id"], inv["id"])
        if not room_invite:
            return None
        reports = [
            r for r in _rows(
                db_client.table("ai_voice_interview_reports")
                .select("room_id, overall_score, competency_scores, partial, created_at")
                .in_("room_id", list(room_invite)).execute()
            )
            if not r.get("partial") and r.get("overall_score") is not None
        ]
        if not reports:
            return None
        latest = max(reports, key=lambda r: str(r.get("created_at") or ""))
        invite = by_invite[room_invite[latest["room_id"]]]
        return {
            "score": int(round(max(0.0, min(100.0, float(latest["overall_score"]))))),
            "source": SOURCE,
            "competency_scores": latest.get("competency_scores") or [],
            "integrity_flag_count": _integrity_count(latest["room_id"]),
            "integrity_review": invite.get("integrity_review"),
            "completed_at": str(latest.get("created_at") or invite.get("completed_at") or ""),
            "room_id": latest["room_id"],
            "invite_id": invite["id"],
            "template_id": invite.get("template_id"),
        }
    except (APIError, KeyError, TypeError, ValueError) as exc:
        logger.warning("Company interview lookup failed for student %s / job %s: %s", student_id, job_id, exc)
        return None
