"""
Application Scoring Service — application_scoring_service.py
───────────────────────────────────────────────────────────
Orchestrates one job-scoped scoring run for a single application:

    application → job → job_weights → job_skills
                            +
    student's latest resume_analyses row (resume text + cached portfolio
    metrics + prior audit)
                            ↓
    job_scoring_agent.available_dimensions(...) — which dimensions have data,
                            ↓                   decided here from the inputs
    job_scoring_agent.score_application(...)  — weighted per THIS job
                            ↓
    job_scoring_agent.finalize_scoring(...)   — unavailable dimensions forced
                            ↓                   to null, composite + weight
                                                coverage recomputed in code
    application_analyses row, keyed by application_id (unique), with the
    exact weights snapshot used; applications.status → scored

Runs in a FastAPI BackgroundTask so the Apply request returns immediately
with status='scoring'. Every failure path sets status to 'scoring_failed'
(never left at 'scoring') and never leaves a half-written analysis.

dimensions.interview uses this company's own AI interview for the job when
one is complete (company_interview_signal.py), else the practice average
(interview_signal_service.py). A finished company interview report triggers a
re-score (rescore=True), which never moves the application's status backwards.
"""

from __future__ import annotations

import logging
from typing import Optional

from postgrest.exceptions import APIError

from ...deps import db_client
from . import job_scoring_agent
from .job_scoring_agent import available_dimensions, finalize_scoring, score_application
from .assessment_signal import get_assessment_signal
from .company_interview_signal import get_company_interview_signal
from .interview_signal_service import get_mock_interview_signal
from .resume_history_service import load_previous_analysis
from ...crud import (
    get_application,
    get_job,
    get_job_skill_names,
    get_job_weights,
    set_application_status,
    upsert_application_analysis,
)

logger = logging.getLogger(__name__)

SCORING_FAILED = "scoring_failed"


class NoResumeAnalysisError(Exception):
    """The student has never run a resume analysis, so there is nothing to
    score. The Apply route checks for this synchronously and returns 409."""


def student_has_scoring_inputs(student_id: str) -> bool:
    return load_previous_analysis(student_id) is not None


def _get_job_scoring_model_version_id() -> Optional[str]:
    """Look up (or create) the model_versions row for the current job-scoring
    prompt, so every analysis is attributable to the prompt that produced it."""
    label = job_scoring_agent.MODEL_VERSION_LABEL
    try:
        existing = (
            db_client.table("model_versions")
            .select("id")
            .eq("version_label", label)
            .limit(1)
            .execute()
        )
        if existing.data:
            return existing.data[0]["id"]
        created = (
            db_client.table("model_versions")
            .insert({
                "version_label": label,
                "prompt_text": job_scoring_agent.SYSTEM_INSTRUCTION,
                "change_notes": "Job-scoped per-application scoring engine (5-dimension, weighted per job_weights).",
            })
            .execute()
        )
        return created.data[0]["id"] if created.data else None
    except APIError as exc:
        logger.warning("Could not resolve job-scoring model_versions row: %s", exc)
        return None


_HIDDEN_FROM_CANDIDATE = "Assessed in this company's interview. Details are shared with the hiring team only."


def build_scoring_meta(
    coverage: float,
    interview_signal: Optional[dict],
    assessment_signal: Optional[dict] = None,
) -> dict:
    """Extra, auditable facts stored next to a score (analysis_json["scoring_meta"]).
    coverage: 0-1 share of the job's weight that sits on scored dimensions.
    interview / assessment: where each dimension came from and how far to trust it
    (null = no data). Integrity counts are information for the hiring team only;
    they never change a score."""
    interview = None
    if interview_signal:
        interview = {
            "source": interview_signal.get("source"),
            "score": interview_signal.get("score"),
            "completed_at": interview_signal.get("completed_at") or interview_signal.get("most_recent_at"),
        }
        if interview_signal.get("source") == "company_interview":
            interview.update(
                competency_scores=interview_signal.get("competency_scores") or [],
                integrity_flag_count=int(interview_signal.get("integrity_flag_count") or 0),
                integrity_review=interview_signal.get("integrity_review"),
            )
        else:
            interview.update(confidence=interview_signal.get("confidence"),
                             attempts_counted=interview_signal.get("attempts_counted"))
    assessment = None
    if assessment_signal:
        assessment = {
            "source": assessment_signal.get("source"),
            "score": assessment_signal.get("score"),
            "raw_score": assessment_signal.get("raw_score"),
            "max_score": assessment_signal.get("max_score"),
            "integrity": assessment_signal.get("integrity") or {},
            "submitted_at": assessment_signal.get("submitted_at"),
        }
    return {"coverage": coverage, "interview": interview, "assessment": assessment}


def candidate_safe_analysis(analysis_json: Optional[dict]) -> dict:
    """The analysis as a CANDIDATE may see it (and as candidate-facing generators, like the prep
    plan, may read it). A company's own interview report is never shown to the candidate, so when
    dimensions.interview came from it, its score, rationale and evidence are withheld and the
    integrity data is dropped. Practice-interview data is the candidate's own and stays.
    Note the composite still reflects the interview: only the interview's own details are hidden."""
    data = dict(analysis_json or {})
    meta = dict(data.get("scoring_meta") or {})
    interview_meta = meta.get("interview") or {}
    dims = dict(data.get("dimensions") or {})
    from_company = (interview_meta.get("source") == "company_interview"
                    or (dims.get("interview") or {}).get("source") == "company_interview")
    if from_company:
        if "interview" in dims:
            dims["interview"] = {"score": None, "rationale": _HIDDEN_FROM_CANDIDATE, "evidence": [],
                                 "source": "company_interview"}
            data["dimensions"] = dims
        meta["interview"] = {"source": "company_interview"}
    elif interview_meta:
        meta["interview"] = {k: v for k, v in interview_meta.items() if k != "integrity_flag_count"}
    if meta:
        data["scoring_meta"] = meta
    return data


def interview_signal_for(application: dict) -> Optional[dict]:
    """The interview evidence for dimensions.interview, best first:
      1. this company's own AI interview for this job (source "company_interview"),
      2. the candidate's practice average (source "practice_average"),
      3. None: the interview dimension stays null."""
    company = get_company_interview_signal(application["student_id"], application["job_id"], application["id"])
    if company:
        return company
    return get_mock_interview_signal(application["student_id"])


# Statuses that a re-score may move to 'scored'. Anything later in the hiring flow
# (shortlisted, in_interview, hired, rejected) is the company's decision and stays.
_RESCORE_PROMOTES = ("applied", "scoring", "scoring_failed")


async def run_scoring_for_application(application_id: str, rescore: bool = False) -> None:
    """Entry point for the BackgroundTask. Self-contained: logs and records the
    failure, raises nothing.

    rescore=True is used when new evidence arrives later (a company interview
    report). It replaces the analysis but never moves an application backwards:
    the status is left alone (only applied / scoring / scoring_failed become
    'scored'), and a failed re-score keeps the previous analysis and status."""
    app_row = get_application(application_id)
    if not app_row:
        logger.warning("Scoring skipped: application %s not found.", application_id)
        return

    def fail(message: str, *args: object) -> None:
        logger.error(message, *args)
        if not rescore:
            set_application_status(application_id, SCORING_FAILED)

    try:
        job = get_job(app_row["job_id"])
        weights = get_job_weights(app_row["job_id"])
        if not job or not weights:
            fail("Scoring aborted for application %s: job or job_weights missing.", application_id)
            return

        prev = load_previous_analysis(app_row["student_id"])
        if prev is None:
            fail("Scoring aborted for application %s: student %s has no resume analysis.",
                 application_id, app_row["student_id"])
            return

        if not rescore:
            set_application_status(application_id, "scoring")

        required_skills = get_job_skill_names(app_row["job_id"])
        interview_signal = interview_signal_for(app_row)
        assessment_signal = get_assessment_signal(application_id)
        # Decided here, from the data, BEFORE the model is called.
        available = available_dimensions(
            resume_text=prev.resume_text,
            portfolio_metrics=prev.portfolio,
            mock_interview_signal=interview_signal,
            has_assessment_data=bool(assessment_signal),
        )
        result = await score_application(
            resume_text=prev.resume_text,
            portfolio_metrics=prev.portfolio,
            prior_resume_audit=prev.result,
            job=job,
            required_skills=required_skills,
            weights=weights,
            available=available,
            mock_interview_signal=interview_signal,
            assessment_signal=assessment_signal,
        )
        outcome = finalize_scoring(result, weights, available,
                                   interview_signal=interview_signal,
                                   assessment_signal=assessment_signal)
        composite = outcome.weighted_composite

        weights_snapshot = {
            "resume_weight": weights["resume_weight"],
            "github_weight": weights["github_weight"],
            "leetcode_weight": weights["leetcode_weight"],
            "interview_weight": weights["interview_weight"],
            "assessment_weight": weights["assessment_weight"],
        }

        upsert_application_analysis({
            "application_id": application_id,
            "student_id": app_row["student_id"],
            "job_id": app_row["job_id"],
            "company_id": app_row["company_id"],
            "model_version_id": _get_job_scoring_model_version_id(),
            "analysis_json": {
                **outcome.result.model_dump(mode="json"),
                "scoring_meta": build_scoring_meta(outcome.coverage, interview_signal, assessment_signal),
            },
            "placement_probability": outcome.result.placement_probability,
            "weighted_composite": composite,
            "weights_snapshot": weights_snapshot,
            "weight_coverage_pct": outcome.weight_coverage_pct,
            "unavailable_dimensions": outcome.unavailable_dimensions,
        })

        current = (get_application(application_id) or app_row).get("status") if rescore else None
        if not rescore or current in _RESCORE_PROMOTES:
            set_application_status(application_id, "scored")
        logger.info(
            "%s application %s (job %s, student %s): composite=%.2f coverage=%.0f%% p=%d interview=%s",
            "Re-scored" if rescore else "Scored", application_id, app_row["job_id"], app_row["student_id"],
            composite, outcome.weight_coverage_pct, outcome.result.placement_probability,
            (interview_signal or {}).get("source"),
        )
    except Exception:  # noqa: BLE001 - background task must never bubble
        logger.exception("Scoring failed for application %s (rescore=%s).", application_id, rescore)
        if rescore:
            return          # keep the previous analysis and status
        try:
            set_application_status(application_id, SCORING_FAILED)
        except Exception:  # noqa: BLE001
            logger.exception("Could not reset status for application %s.", application_id)


def find_application_for_interview_invite(invite: dict) -> Optional[str]:
    """The application a company interview invite belongs to, or None.
    invite.application_id when the company invited from the applicant list;
    otherwise the student's application to the template's job."""
    if invite.get("application_id"):
        return invite["application_id"]
    if not invite.get("student_id") or not invite.get("template_id"):
        return None
    tpl = (db_client.table("ai_interview_templates").select("job_id, company_id")
           .eq("id", invite["template_id"]).limit(1).execute().data or [])
    if not tpl or not tpl[0].get("job_id"):
        return None
    apps = (db_client.table("applications").select("id, company_id")
            .eq("student_id", invite["student_id"]).eq("job_id", tpl[0]["job_id"]).limit(1).execute().data or [])
    if not apps or apps[0].get("company_id") != tpl[0].get("company_id"):
        return None
    return apps[0]["id"]
