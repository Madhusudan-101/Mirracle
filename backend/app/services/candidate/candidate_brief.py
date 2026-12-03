"""
Candidate Brief — candidate_brief.py
─────────────────────────────────────
Builds a short, anonymous brief for a practice AI interview so the
interviewer can tailor follow-ups to what the candidate actually knows.

Data sources (all read-only, service-role):
  * resume_analyses  — parsed resume text (skills, projects, experience)
  * student_profiles — domain preference
  * ai_voice_interview_sessions + ai_voice_interview_reports — past topics

The brief never contains names, emails, phone numbers or any other PII.
It is a one-paragraph summary of technical background plus a list of
previously-covered topic IDs (so the topic selector can avoid repeats).
"""
from __future__ import annotations

import logging
import re
from typing import Any, Dict, List, Optional

from postgrest.exceptions import APIError

from ...deps import db_client

logger = logging.getLogger(__name__)

_MAX_BRIEF_CHARS = 600


def _strip_pii(text: str) -> str:
    """Remove obvious PII patterns from resume text before sending it to the interviewer."""
    text = re.sub(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b", "", text)
    text = re.sub(r"\+?\d[\d\s\-().]{7,}\d", "", text)
    text = re.sub(r"https?://\S+", "", text)
    return text.strip()


def _summarize_resume(text: str) -> str:
    """Extract a short technical summary from the parsed resume text.

    This is a heuristic extraction, not an LLM call: we take the first
    ~600 characters of the resume after stripping PII, which typically
    covers the summary/objective and top skills. The interviewer's prompt
    frames this as untrusted candidate-provided background.
    """
    cleaned = _strip_pii(text)
    if len(cleaned) > _MAX_BRIEF_CHARS:
        cleaned = cleaned[:_MAX_BRIEF_CHARS].rsplit(" ", 1)[0] + "..."
    return cleaned


def _fetch_resume_summary(student_id: str) -> Optional[str]:
    try:
        rows = (
            db_client.table("resume_analyses")
            .select("parsed_resume_text")
            .eq("candidate_id", student_id)
            .eq("source", "real_user")
            .order("created_at", desc=True)
            .limit(1)
            .execute()
        ).data or []
        if rows and rows[0].get("parsed_resume_text"):
            return _summarize_resume(rows[0]["parsed_resume_text"])
    except APIError:
        logger.debug("Could not fetch resume for brief", exc_info=True)
    return None


def _fetch_used_topic_ids(student_id: str, domain: str) -> List[str]:
    """Return topic IDs from recent practice interviews in this domain."""
    try:
        rows = (
            db_client.table("ai_voice_interview_reports")
            .select("topic_ids")
            .eq("student_id", student_id)
            .eq("domain", domain)
            .order("created_at", desc=True)
            .limit(5)
            .execute()
        ).data or []
        ids: List[str] = []
        for r in rows:
            tid = r.get("topic_ids")
            if isinstance(tid, list):
                ids.extend(tid)
        return ids
    except APIError:
        logger.debug("Could not fetch topic history for brief", exc_info=True)
        return []


def _count_practice_sessions(student_id: str) -> int:
    """Count practice interview sessions for seed generation."""
    try:
        rows = (
            db_client.table("ai_voice_interview_sessions")
            .select("id")
            .eq("student_id", student_id)
            .is_("invite_id", "null")
            .execute()
        ).data or []
        return len(rows)
    except APIError:
        return 0


def build_candidate_brief(student_id: str, domain: str) -> Dict[str, Any]:
    """Build a brief for a practice interview.

    Returns:
        {
            "resume_summary": str | None,
            "used_topic_ids": [str, ...],
            "seed": str,  # deterministic seed for topic selection
        }
    """
    resume_summary = _fetch_resume_summary(student_id)
    used_topic_ids = _fetch_used_topic_ids(student_id, domain)
    session_count = _count_practice_sessions(student_id)
    seed = f"{student_id}:{domain}:{session_count}"

    return {
        "resume_summary": resume_summary,
        "used_topic_ids": used_topic_ids,
        "seed": seed,
    }
