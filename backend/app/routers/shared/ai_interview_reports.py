"""
Internal AI Interview Reports Webhook — /internal/ai-interview-reports
───────────────────────────────────────────────────────────────────────
Server-to-server endpoint called by the AI interview agent (ai-interviewer/)
once it has graded an interview. Authenticated with a shared secret, compared
in constant time. Persists into public.ai_voice_interview_reports via the
service-role client and marks the matching session completed.

The student is NEVER taken from the payload: it is looked up from the session
row the backend created in POST /candidate/ai-interview/session, so a leaked
secret still cannot attribute a report to an arbitrary student.
"""

from __future__ import annotations

import hmac
import logging
import os
from datetime import datetime, timezone
from typing import Any, Dict, List, Literal, Optional

from fastapi import APIRouter, BackgroundTasks, Header, HTTPException
from postgrest.exceptions import APIError
from pydantic import BaseModel, Field, field_validator

from ...crud import get_company_names, get_profiles_basic
from ...deps import db_client
from ...services.ai_interview.maintenance import run_maintenance
from ...services.ai_interview.people import company_owner_email, display_name
from ...services.notifications import ai_interview_emails
from ..candidate.ai_interview import MAX_EVENTS_PER_SESSION, VIDEO_KINDS

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/internal", tags=["internal"])


def _verify_secret(authorization: Optional[str]) -> None:
    secret = os.getenv("AI_INTERVIEW_SHARED_SECRET")
    if not secret:
        raise HTTPException(status_code=503, detail="AI interview integration is not configured")
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing bearer token")
    if not hmac.compare_digest(authorization.split(" ", 1)[1], secret):
        raise HTTPException(status_code=401, detail="Invalid bearer token")


def _score(v: Optional[float]) -> Optional[float]:
    return None if v is None else max(0.0, min(100.0, float(v)))


def _notify_finished(inv: dict, *, partial: bool) -> None:
    """Tell the hiring team the report is ready and confirm to the candidate it arrived. Best effort."""
    try:
        trows = db_client.table("ai_interview_templates").select("role_title").eq("id", inv["template_id"]).limit(1).execute().data or []
        role = trows[0]["role_title"] if trows else "the role"
        company = get_company_names([inv["company_id"]]).get(inv["company_id"], "the company")
        person = (get_profiles_basic([inv.get("student_id")]).get(inv.get("student_id")) if inv.get("student_id") else None)
        owner = company_owner_email(inv["company_id"])
        if owner:
            ai_interview_emails.send_report_ready(
                to=owner, company=company, role=role, partial=partial,
                candidate=display_name(person, inv["email"]),
            )
        ai_interview_emails.send_submission_confirmation(to=inv["email"], company=company, role=role)
    except Exception:  # noqa: BLE001
        logger.exception("finish notifications failed")


# PostgREST codes for "that column does not exist" (a migration that wasn't run yet).
_MISSING_COLUMN_CODES = {"PGRST204", "42703"}
_GRADING_COLUMNS = ("score_evidence", "not_assessed", "grader_spread", "grader_runs", "low_grader_agreement",
                    "transcript_source")


def _upsert_report(row: dict):
    """Upsert the report. If the grading-audit columns are missing (the migration wasn't
    run yet), store the report without them rather than losing it."""
    try:
        return db_client.table("ai_voice_interview_reports").upsert(row, on_conflict="room_id").execute()
    except APIError as e:
        if getattr(e, "code", None) not in _MISSING_COLUMN_CODES:
            raise
        logger.warning("Grading audit columns missing (run db/ai_interview_grading_migration.sql): %s", e)
        base = {k: v for k, v in row.items() if k not in _GRADING_COLUMNS}
        return db_client.table("ai_voice_interview_reports").upsert(base, on_conflict="room_id").execute()


class CompetencyScoreIn(BaseModel):
    """One rubric competency as graded by the agent. Lenient on purpose: a model that
    answers on a 0-10 scale or leaves a score out must not make the whole report fail."""
    name: str = Field(default="", max_length=60)
    score: Optional[float] = None  # 0-100
    weight: Optional[float] = None
    evidence: str = Field(default="", max_length=2000)
    # True when the grader gave a score but its quote could not be found in what the candidate said:
    # the score was dropped and so was the quote (ai-interviewer/grading.py).
    evidence_unverified: bool = False


class AiInterviewReportIn(BaseModel):
    room_id: str = Field(min_length=1, max_length=64)
    partial: bool = False
    overall_score: Optional[float] = None
    technical_score: Optional[float] = None
    communication_score: Optional[float] = None
    strengths: List[str] = Field(default_factory=list)
    weaknesses: List[str] = Field(default_factory=list)
    red_flags: List[str] = Field(default_factory=list)
    per_question: List[Any] = Field(default_factory=list)
    final_recommendation: Optional[str] = None
    report_markdown: Optional[str] = None
    transcript: Optional[str] = None
    # 'verbatim': graded from the real turns (POST /internal/ai-interview-turns). 'summary': only the
    # interviewer's own notes were available, so the report is not word for word.
    transcript_source: Optional[Literal["verbatim", "summary"]] = None
    duration_seconds: Optional[int] = None
    competency_scores: List[CompetencyScoreIn] = Field(default_factory=list, max_length=8)
    # Evidence anchoring (ai-interviewer/grading.py): the transcript quote behind each of the
    # three headline scores, and which scores were dropped for lack of a real quote.
    score_evidence: Dict[str, str] = Field(default_factory=dict)
    not_assessed: List[str] = Field(default_factory=list, max_length=60)
    # The structured grading ran grader_runs times; grader_spread is max minus min of the runs'
    # overall scores (null with a single run) and low_grader_agreement says the runs disagreed.
    grader_spread: Optional[float] = Field(default=None, ge=0, le=100)
    grader_runs: Optional[int] = Field(default=None, ge=1, le=10)
    low_grader_agreement: bool = False
    topic_ids: List[str] = Field(default_factory=list, max_length=20)


def _queue_rescore(background_tasks: BackgroundTasks, invite_id: str) -> None:
    """A finished company interview is new evidence for the candidate's job score:
    re-score the matching application in the background. Best effort only: any
    failure here is logged and never affects the report submission."""
    try:
        from ...services.candidate.application_scoring_service import (
            find_application_for_interview_invite, run_scoring_for_application,
        )
        rows = db_client.table("ai_interview_invites").select("*").eq("id", invite_id).limit(1).execute().data or []
        application_id = find_application_for_interview_invite(rows[0]) if rows else None
        if application_id:
            background_tasks.add_task(run_scoring_for_application, application_id, True)
    except Exception:  # noqa: BLE001
        logger.exception("Could not queue a re-score for interview invite %s", invite_id)


@router.post("/ai-interview-reports", status_code=201)
def ingest_ai_interview_report(
    body: AiInterviewReportIn,
    background_tasks: BackgroundTasks,
    authorization: Optional[str] = Header(None),
) -> dict:
    _verify_secret(authorization)

    sess = (
        db_client.table("ai_voice_interview_sessions")
        .select("student_id, domain, invite_id")
        .eq("room_id", body.room_id)
        .limit(1)
        .execute()
    ).data
    if not sess:
        raise HTTPException(status_code=404, detail="Unknown interview session")

    row = {
        "room_id": body.room_id,
        "student_id": sess[0]["student_id"],
        "domain": sess[0]["domain"],
        "partial": body.partial,
        "overall_score": _score(body.overall_score),
        "technical_score": _score(body.technical_score),
        "communication_score": _score(body.communication_score),
        "strengths": body.strengths,
        "weaknesses": body.weaknesses,
        "red_flags": body.red_flags,
        "per_question": body.per_question,
        "final_recommendation": body.final_recommendation,
        "report_markdown": body.report_markdown,
        "transcript": body.transcript,
        "duration_seconds": body.duration_seconds,
        "competency_scores": [
            {"name": c.name, "score": _score(c.score), "weight": c.weight, "evidence": c.evidence,
             **({"evidence_unverified": True} if c.evidence_unverified else {})}
            for c in body.competency_scores
        ],
        # A company interview belongs to the hiring team: the candidate does not see its report.
        "candidate_visible": not sess[0].get("invite_id"),
    }
    if body.topic_ids:
        row["topic_ids"] = body.topic_ids
    # Grading audit fields (db/ai_interview_grading_migration.sql).
    grading = {
        "score_evidence": {k: str(v)[:600] for k, v in body.score_evidence.items()
                           if k in ("overall", "technical", "communication")},
        "not_assessed": [str(x)[:120] for x in body.not_assessed],
        "grader_spread": body.grader_spread,
        "grader_runs": body.grader_runs,
        "low_grader_agreement": body.low_grader_agreement,
        "transcript_source": body.transcript_source,
    }

    try:
        # room_id is unique, so the agent retrying the webhook updates in place.
        res = _upsert_report({**row, **grading})
    except Exception as e:
        # Not the exception text: a database error can quote the failing row, which holds the transcript.
        logger.error("ai_interview_reports upsert failed (%s, code=%s)", type(e).__name__, getattr(e, "code", None))
        raise HTTPException(status_code=500, detail="Insert failed")

    # Best effort: the report row above is what matters.
    try:
        db_client.table("ai_voice_interview_sessions").update({
            "status": "abandoned" if body.partial else "completed",
            "ended_at": datetime.now(timezone.utc).isoformat(),
        }).eq("room_id", body.room_id).execute()
    except Exception:  # noqa: BLE001
        logger.exception("ai_voice_interview_sessions status update failed")

    invite_id = sess[0].get("invite_id")
    if invite_id:
        try:
            rows = db_client.table("ai_interview_invites").select("*").eq("id", invite_id).limit(1).execute().data or []
            inv = rows[0] if rows else None
            already_done = bool(inv and inv.get("status") == "completed")
            db_client.table("ai_interview_invites").update({
                "status": "completed",
                "completed_at": datetime.now(timezone.utc).isoformat(),
            }).eq("id", invite_id).execute()
            if inv and not already_done:  # an agent retry must not email people twice
                _notify_finished(inv, partial=body.partial)
        except Exception:  # noqa: BLE001
            logger.exception("ai_interview_invites completion update failed")
        if not body.partial:
            _queue_rescore(background_tasks, invite_id)

    return {"ok": True, "id": (res.data or [{}])[0].get("id")}


# ── the real conversation, one row per turn ─────────────────────────
# The agent records what was actually said (its own captured session events; an LLM never writes here)
# and sends it in small batches. The report is graded from these turns, not from the interviewer's summaries.
MAX_TURNS_PER_INTERVIEW = 300
MAX_TURN_CHARS = 4000
MAX_TURNS_PER_REQUEST = 50
_MISSING_TABLE_CODES = {"PGRST205", "42P01"}


class TurnIn(BaseModel):
    turn_index: int = Field(ge=0, lt=MAX_TURNS_PER_INTERVIEW)
    speaker: Literal["candidate", "interviewer"]
    text: str = Field(max_length=MAX_TURN_CHARS)
    spoken_at: datetime

    @field_validator("text")
    @classmethod
    def _not_blank(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("text must not be empty")
        return v


class TurnsIn(BaseModel):
    room_id: str = Field(min_length=1, max_length=64)
    turns: List[TurnIn] = Field(min_length=1, max_length=MAX_TURNS_PER_REQUEST)


@router.post("/ai-interview-turns", status_code=201)
def ingest_ai_interview_turns(
    body: TurnsIn,
    authorization: Optional[str] = Header(None),
) -> dict:
    """Store a batch of conversation turns. Idempotent: (room_id, turn_index) is unique and the batch is
    upserted, so the agent resending after a timeout changes nothing. Refused unless the candidate gave
    audio consent when starting. The student is taken from the session row, never from the payload.
    Nothing here logs what was said."""
    _verify_secret(authorization)

    sess = (
        db_client.table("ai_voice_interview_sessions")
        .select("student_id, audio_consent")
        .eq("room_id", body.room_id)
        .limit(1)
        .execute()
    ).data
    if not sess:
        raise HTTPException(status_code=404, detail="Unknown interview session")
    if not sess[0].get("audio_consent"):
        raise HTTPException(status_code=403, detail="Candidate did not consent to audio transcription")

    # One row per index even if a batch repeats one (the last copy wins), as the upsert requires.
    latest = {t.turn_index: t for t in body.turns}
    rows = [
        {
            "room_id": body.room_id,
            "student_id": sess[0]["student_id"],
            "turn_index": t.turn_index,
            "speaker": t.speaker,
            "text": t.text,
            "spoken_at": t.spoken_at.isoformat(),
        }
        for t in sorted(latest.values(), key=lambda t: t.turn_index)
    ]
    try:
        db_client.table("ai_voice_interview_turns").upsert(rows, on_conflict="room_id,turn_index").execute()
    except Exception as e:  # noqa: BLE001
        code = getattr(e, "code", None)
        logger.error("ai_interview_turns upsert failed (%s, code=%s)", type(e).__name__, code)
        if code in _MISSING_TABLE_CODES:
            raise HTTPException(status_code=503, detail="Run db/ai_interview_turns_migration.sql")
        raise HTTPException(status_code=500, detail="Could not store turns")
    return {"accepted": len(rows)}


class VideoEventIn(BaseModel):
    kind: str
    offset_seconds: int = Field(ge=0, le=24 * 3600)


class VideoEventsIn(BaseModel):
    room_id: str = Field(min_length=1, max_length=64)
    events: List[VideoEventIn] = Field(min_length=1, max_length=20)


@router.post("/ai-interview-integrity", status_code=201)
def ingest_video_integrity(
    body: VideoEventsIn,
    authorization: Optional[str] = Header(None),
) -> dict:
    """Video-check observations from the interviewer agent (no face, more than one
    person, camera blocked). Stored only if the candidate consented to video
    analysis when starting, and only while the interview is live. The student is
    taken from the session row, never from the payload."""
    _verify_secret(authorization)
    bad = sorted({e.kind for e in body.events if e.kind not in VIDEO_KINDS})
    if bad:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown event kind. Must be one of: {', '.join(VIDEO_KINDS)}",
        )

    sess = (
        db_client.table("ai_voice_interview_sessions")
        .select("student_id, status, video_consent")
        .eq("room_id", body.room_id)
        .limit(1)
        .execute()
    ).data
    if not sess:
        raise HTTPException(status_code=404, detail="Unknown interview session")
    row = sess[0]
    if not row.get("video_consent"):
        raise HTTPException(status_code=403, detail="Candidate did not consent to video analysis")
    if row.get("status") != "started":
        raise HTTPException(status_code=409, detail="This interview has already finished")

    existing = (
        db_client.table("ai_voice_interview_integrity_events")
        .select("id", count="exact")
        .eq("room_id", body.room_id)
        .execute()
    )
    room_left = MAX_EVENTS_PER_SESSION - (existing.count or 0)
    batch = body.events[: max(0, room_left)]
    if batch:
        try:
            db_client.table("ai_voice_interview_integrity_events").insert([
                {
                    "room_id": body.room_id,
                    "student_id": row["student_id"],
                    "kind": e.kind,
                    "offset_seconds": e.offset_seconds,
                    "source": "agent",
                }
                for e in batch
            ]).execute()
        except Exception as e:  # noqa: BLE001
            logger.exception("video integrity insert failed")
            raise HTTPException(status_code=500, detail=f"Insert failed: {e}")
    return {"accepted": len(batch)}


@router.post("/ai-interview/maintenance")
def ai_interview_maintenance(authorization: Optional[str] = Header(None)) -> dict:
    """Scheduled upkeep: expiry reminders, closing stuck interviews, optional transcript retention.
    Call it every 15 minutes from any scheduler, with the shared secret."""
    _verify_secret(authorization)
    return run_maintenance()
