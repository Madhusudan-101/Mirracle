"""Reading back the real conversation (the turns the interviewer agent captured).

Report detail responses do not carry the transcript: the page asks for it only when someone opens it,
through the turns endpoints, which both use this loader. Older reports have no turn rows; they only
have the single `transcript` text (the interviewer's summaries), which is returned as `legacy_transcript`.
Nothing in here logs what was said.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

from postgrest.exceptions import APIError

from ...deps import db_client

_MISSING_TABLE_CODES = {"PGRST205", "42P01"}


def load_transcript(room_id: str, report: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    try:
        rows = (
            db_client.table("ai_voice_interview_turns")
            .select("turn_index, speaker, text, spoken_at")
            .eq("room_id", room_id)
            .order("turn_index")
            .execute()
        ).data or []
    except APIError as e:
        if getattr(e, "code", None) not in _MISSING_TABLE_CODES:   # the migration was not run yet: no turns
            raise
        rows = []
    report = report or {}
    return {
        # 'verbatim' = graded from these turns; 'summary' = the interviewer's own notes (not word for word);
        # None = a report from before this was recorded.
        "transcript_source": report.get("transcript_source"),
        "turns": rows,
        "legacy_transcript": None if rows else (report.get("transcript") or None),
    }
