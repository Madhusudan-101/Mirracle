"""
LLM usage quota — llm_quota.py
──────────────────────────────
Per-user, per-day limit on the routes that call Gemini, so one account (or a
leaked token) cannot run up the model bill.

Usage is counted in Postgres (public.llm_usage_daily via the
public.consume_llm_quota function, db/llm_usage_migration.sql), never in
process memory: the API runs on several servers, and the function counts and
checks in one atomic statement so parallel requests cannot bypass the limit.

Call ``charge_llm_call(user_id, group)`` right BEFORE the model call — after
the route's own validation (so a 400 for a bad upload costs nothing) and only
on the code path that really calls the model (a cached prep plan is free).
A call that then fails at the model is not refunded.

Limits (per user, per UTC day), overridable with environment variables:

    analysis  LLM_DAILY_LIMIT_ANALYSIS  default 20   resume / LinkedIn / profile analysis
    drafts    LLM_DAILY_LIMIT_DRAFTS    default 30   cover letter + screener answers, prep plan,
                                                     resume tailoring, JD draft, rubric draft
    oa_validate  OA_VALIDATE_DAILY_LIMIT  default 30  OA problem validation runs (executes company
                                                     code in the judge). Counted per COMPANY: the
                                                     caller passes the company id as the subject.
"""

from __future__ import annotations

import logging
import os
from datetime import date, datetime, time, timedelta, timezone
from typing import Dict, Tuple

from fastapi import HTTPException

from ..deps import db_client

logger = logging.getLogger(__name__)

ANALYSIS = "analysis"
DRAFTS = "drafts"
OA_VALIDATE = "oa_validate"

# group -> (env var, default limit, label used in the 429 message)
_GROUPS: Dict[str, Tuple[str, int, str]] = {
    ANALYSIS: ("LLM_DAILY_LIMIT_ANALYSIS", 20, "AI analysis"),
    DRAFTS: ("LLM_DAILY_LIMIT_DRAFTS", 30, "AI drafting"),
    OA_VALIDATE: ("OA_VALIDATE_DAILY_LIMIT", 30, "problem validation"),
}


def utc_now() -> datetime:
    """Single clock for the quota (tests replace it to cross midnight)."""
    return datetime.now(timezone.utc)


def daily_limit(group: str) -> int:
    env_name, default, _ = _GROUPS[group]
    raw = (os.getenv(env_name) or "").strip()
    if not raw:
        return default
    try:
        return max(0, int(raw))
    except ValueError:
        logger.warning("%s=%r is not an integer — using the default %d.", env_name, raw, default)
        return default


def _next_reset(today: date) -> datetime:
    return datetime.combine(today + timedelta(days=1), time.min, tzinfo=timezone.utc)


def _first_row(data) -> dict:
    if isinstance(data, list):
        return data[0] if data else {}
    return data or {}


def charge_llm_call(user_id: str, group: str) -> None:
    """Count one call for this subject (a user id; for oa_validate, the company id). Raises 429 when the daily limit is
    reached and 503 when usage cannot be recorded (fails closed: an unmetered
    model call is exactly what this guards against)."""
    if group not in _GROUPS:
        raise ValueError(f"Unknown LLM quota group: {group}")
    now = utc_now()
    today = now.date()
    limit = daily_limit(group)

    try:
        res = db_client.rpc("consume_llm_quota", {
            "p_user_id": user_id,
            "p_route_group": group,
            "p_usage_date": today.isoformat(),
            "p_limit": limit,
        }).execute()
        row = _first_row(res.data)
    except Exception:  # noqa: BLE001 — any DB failure is handled the same way
        logger.exception("LLM quota check failed for user %s (group %s)", user_id, group)
        raise HTTPException(
            status_code=503,
            detail=(
                "This feature is temporarily unavailable: usage limits could not be checked. "
                "If this persists, run backend/db/llm_usage_migration.sql."
            ),
        )

    if row.get("allowed"):
        return

    reset_at = _next_reset(today)
    retry_after = max(1, int((reset_at - now).total_seconds()))
    label = _GROUPS[group][2]
    raise HTTPException(
        status_code=429,
        detail=(
            f"Daily limit reached for {label} ({limit} per day). "
            f"It resets at {reset_at.strftime('%Y-%m-%d %H:%M')} UTC."
        ),
        headers={
            "Retry-After": str(retry_after),
            "X-Quota-Limit": str(limit),
            "X-Quota-Reset": reset_at.isoformat().replace("+00:00", "Z"),
        },
    )
