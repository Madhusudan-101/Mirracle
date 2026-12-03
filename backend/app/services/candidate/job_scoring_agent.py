"""
Job-Scoped Scoring Agent — job_scoring_agent.py
────────────────────────────────────────────────
Evaluates ONE candidate against ONE specific job, weighted by THAT job's
own slider config. This is deliberately NOT a generic student-level score:
every call is bound to a single application and re-run with the job's
weights, so the same student applying to two jobs gets two different,
independently-computed results.

Inputs (all already cached from the candidate's onboarding / resume run):
  * resume text
  * verified portfolio metrics JSON (GitHub / LeetCode / Codeforces)
  * the prior resume-authenticity audit JSON
  * the JD context (title, description, required skills, experience, domain)
  * the job's job_weights row (resume / github / leetcode / interview / assessment)

Output: a 5-dimension breakdown + skills match + recruiter verdict +
placement probability. The weighted composite is computed in Python from
the per-dimension scores × this job's weights (renormalized over the
dimensions that actually have data) so the number is auditable.

Which dimensions have data is decided IN CODE, from the inputs, before the
model is called (``available_dimensions``) — never by the model. After the
model answers, ``finalize_scoring`` forces every unavailable dimension to
null (whatever the model returned), recomputes the composite over the
available ones only and reports the weight coverage. The model's output is
validated against a strict schema; one invalid answer is retried once, a
second raises ``ScoringValidationError``.

Model : gemini-3.5-flash (with fallbacks), google-genai SDK — same pattern
        as resume_analyzer_agent._generate_analysis.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Literal, NamedTuple, Optional

from google import genai
from google.genai import types as genai_types
from pydantic import BaseModel, ConfigDict, Field, ValidationError

logger = logging.getLogger(__name__)

_MODEL_CANDIDATES: List[str] = [
    "gemini-3.5-flash",
    "gemini-3.1-flash-lite",
    "gemini-2.0-flash",
]

# Bump when SYSTEM_INSTRUCTION changes materially (tracked in model_versions).
# v2: dimensions.interview is now fed by the mock-interview signal when the
# candidate has completed AI Interview Studio sessions.
# v3: data availability decided in code and enforced after the model answers;
# temperature 0; strict output schema.
# v4: dimensions.interview comes from the company's own AI interview for the job
# when there is one (else the practice average), and records its source.
MODEL_VERSION_LABEL = "job-scoring-v4"

_DIMENSIONS = ("resume", "github", "leetcode", "interview", "assessment")

_WEIGHT_KEYS = {dim: f"{dim}_weight" for dim in _DIMENSIONS}

# One invalid model answer is retried once; the second failure is final.
_MAX_VALIDATION_ATTEMPTS = 2


def _get_client() -> genai.Client:
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY is not set. Add it to your .env file.")
    return genai.Client(api_key=api_key)


# ── Response schema (Pydantic) ───────────────────────────────────────

class _Strict(BaseModel):
    # The model must return exactly the schema — an unknown field is invalid
    # output (retried once), not silently ignored.
    model_config = ConfigDict(extra="forbid")


class DimensionScore(_Strict):
    score: Optional[int] = Field(
        default=None, ge=0, le=100,
        description="0-100 for this dimension, or null if there is no data to assess it.",
    )
    rationale: str = Field(..., description="Why this score / why no data.")
    evidence: List[str] = Field(
        default_factory=list,
        description="Concrete signals from the resume / portfolio that back this score.",
    )
    # Set by the server, never by the model (it is not in _RESPONSE_SCHEMA). For the
    # interview dimension: "company_interview" or "practice_average". Older stored
    # analyses simply do not have it.
    source: Optional[str] = Field(default=None, description="Where the score came from (server-set).")


class SkillsMatch(_Strict):
    matched: List[str] = Field(default_factory=list)
    missing: List[str] = Field(default_factory=list)
    coverage_pct: int = Field(0, ge=0, le=100)


class RecruiterVerdict(_Strict):
    label: str = Field(..., description="2-4 word verdict, e.g. 'Strong Fit', 'Borderline'.")
    summary: str = Field(..., description="2-3 sentence justification grounded in this JD.")
    recommendation: Literal["advance", "consider", "hold", "reject"] = Field(
        ...,
        description="One of: 'advance', 'consider', 'hold', 'reject' — the recruiter's next step.",
    )


class JobScoringDimensions(_Strict):
    resume: DimensionScore
    github: DimensionScore
    leetcode: DimensionScore
    interview: DimensionScore
    assessment: DimensionScore


class JobScoringResult(_Strict):
    dimensions: JobScoringDimensions
    skills_match: SkillsMatch
    placement_probability: int = Field(
        ..., ge=0, le=100,
        description="Likelihood this candidate is placed for THIS role, given its weights.",
    )
    recruiter_verdict: RecruiterVerdict


_RESPONSE_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "dimensions": {
            "type": "object",
            "properties": {
                dim: {
                    "type": "object",
                    "properties": {
                        "score": {
                            "type": ["integer", "null"],
                            "description": "0-100, or null when there is no data for this dimension.",
                        },
                        "rationale": {"type": "string"},
                        "evidence": {"type": "array", "items": {"type": "string"}},
                    },
                    "required": ["rationale", "evidence"],
                }
                for dim in _DIMENSIONS
            },
            "required": list(_DIMENSIONS),
        },
        "skills_match": {
            "type": "object",
            "properties": {
                "matched": {"type": "array", "items": {"type": "string"}},
                "missing": {"type": "array", "items": {"type": "string"}},
                "coverage_pct": {"type": "integer"},
            },
            "required": ["matched", "missing", "coverage_pct"],
        },
        "placement_probability": {"type": "integer"},
        "recruiter_verdict": {
            "type": "object",
            "properties": {
                "label": {"type": "string"},
                "summary": {"type": "string"},
                "recommendation": {"type": "string", "enum": ["advance", "consider", "hold", "reject"]},
            },
            "required": ["label", "summary", "recommendation"],
        },
    },
    "required": ["dimensions", "skills_match", "placement_probability", "recruiter_verdict"],
}


SYSTEM_INSTRUCTION = (
    "You are a senior technical recruiter scoring ONE candidate for ONE specific job. "
    "You are given the job description, its required skills, and the hiring team's WEIGHT "
    "CONFIG for this job (how much Resume, GitHub, LeetCode, Interview, and Assessment each "
    "matter for THIS role). You are also given the candidate's resume text, their verified "
    "portfolio metrics (GitHub / LeetCode / Codeforces), and a prior resume-authenticity "
    "audit.\n\n"
    "A DATA AVAILABILITY block tells you which dimensions have data. It is decided by the "
    "platform from the inputs and is final: every dimension marked UNAVAILABLE must have "
    "score null, and every dimension marked AVAILABLE must have an integer score 0-100. "
    "(Scores for unavailable dimensions are discarded by the server anyway.)\n\n"
    "Produce a strict JSON object matching the schema:\n"
    "1. dimensions.resume — 0-100 for how well the resume itself (experience, projects, "
    "clarity, relevance to THIS JD) supports this application.\n"
    "2. dimensions.github — 0-100 from the verified GitHub metrics (project depth, activity, "
    "relevance to the JD's stack).\n"
    "3. dimensions.leetcode — 0-100 from verified LeetCode/Codeforces DSA signal.\n"
    "4. dimensions.interview - when available, it comes from the INTERVIEW SIGNAL block. The "
    "block says whether it is THIS company's own AI interview for this job or the candidate's "
    "practice average. Use its score; the server sets the final number in code. For a company "
    "interview, the rationale should summarise the competency results it lists. For a practice "
    "average, the rationale MUST state the attempt count and confidence level (e.g. 'Based on "
    "5 completed practice interviews, medium confidence') and must never describe it as a "
    "company interview result.\n"
    "5. dimensions.assessment - when available, it comes from the ASSESSMENT SIGNAL block "
    "below (the candidate's own completed OA for this job). Use that score; the server "
    "sets the final number in code. The rationale should summarise the result; never "
    "treat integrity flags as a penalty, they are shown to the hiring team as information.\n"
    "For an UNAVAILABLE dimension, set score to null and rationale to 'No data.'\n\n"
    "skills_match — compare the JD's required skills against everything credible in the resume "
    "+ verified portfolio. matched / missing are skill names; coverage_pct = matched / total "
    "required, 0-100.\n\n"
    "placement_probability — 0-100, the chance this candidate would actually be placed for "
    "THIS role. Weigh the dimensions BY THE JOB'S WEIGHT CONFIG you were given: a job that "
    "weights LeetCode heavily should punish a weak/absent LeetCode signal much harder than a "
    "job that weights it lightly. UNAVAILABLE dimensions should be treated as 'unknown', not "
    "zero — lower confidence, not an automatic fail. Be realistic and calibrated, not "
    "generous.\n\n"
    "recruiter_verdict.recommendation must be exactly one of: advance, consider, hold, reject.\n"
    "Never wrap the JSON in prose or markdown fences."
)


def assessment_signal_text(signal: Dict[str, Any]) -> str:
    """The ASSESSMENT SIGNAL block for the prompt."""
    integ = signal.get("integrity") or {}
    return (
        "ASSESSMENT SIGNAL (source: online_assessment - the candidate's own completed OA for this job; "
        "use this as the basis for dimensions.assessment):\n"
        f"  score: {signal.get('score')} / 100\n"
        f"  raw_score: {signal.get('raw_score')} of {signal.get('max_score')}\n"
        f"  submitted_at: {signal.get('submitted_at')}\n"
        "  integrity (for the hiring team's information, never a penalty): "
        f"tab_switches={integ.get('tab_switches', 0)}, "
        f"fullscreen_exits={integ.get('fullscreen_exits', 0)}, "
        f"paste_events={integ.get('paste_events', 0)}\n"
    )


def interview_signal_text(signal: Dict[str, Any]) -> str:
    """The INTERVIEW SIGNAL block for the prompt (company interview or practice average)."""
    if signal.get("source") == "company_interview":
        comps = "\n".join(
            f"    - {c.get('name')}: {c.get('score') if c.get('score') is not None else 'not assessed'}"
            f" (weight {c.get('weight')})"
            for c in (signal.get("competency_scores") or [])
        ) or "    (none recorded)"
        return (
            "INTERVIEW SIGNAL (source: company_interview - THIS company's own AI interview for this "
            "job, graded against the company's rubric; use this as the basis for dimensions.interview). "
            "The candidate is NOT shown the interview results: mention them only in "
            "dimensions.interview.rationale, never in recruiter_verdict, skills_match or any other "
            "dimension:\n"
            f"  overall_score: {signal.get('score')}\n"
            f"  completed_at: {signal.get('completed_at')}\n"
            f"  competency_scores:\n{comps}\n"
        )
    return (
        "INTERVIEW SIGNAL (source: practice_average - recency-weighted aggregate of the candidate's "
        "own COMPLETED AI Interview Studio PRACTICE sessions; general interviewing ability, not "
        "job-specific and not an interview run by this company; use this as the basis for "
        "dimensions.interview):\n"
        f"  aggregated_score: {signal.get('score')}\n"
        f"  confidence: {signal.get('confidence')}\n"
        f"  completed_sessions_counted: {signal.get('attempts_counted')}\n"
        f"  most_recent_at: {signal.get('most_recent_at')}\n"
    )


def _truncate(text: str, limit: int = 12000) -> str:
    return text if len(text) <= limit else text[:limit] + "\n…[truncated]"


class ScoringValidationError(ValueError):
    """The model's output failed strict validation on every allowed attempt.
    The scoring pipeline marks the application 'scoring_failed'."""


# ── Data availability (decided in code, never by the model) ──────────

def _portfolio_part(portfolio_metrics: Any, key: str) -> Any:
    if portfolio_metrics is None:
        return None
    if isinstance(portfolio_metrics, dict):
        return portfolio_metrics.get(key)
    return getattr(portfolio_metrics, key, None)


def available_dimensions(
    *,
    resume_text: Optional[str],
    portfolio_metrics: Any,
    mock_interview_signal: Optional[Dict[str, Any]],
    has_assessment_data: bool = False,
) -> Dict[str, bool]:
    """Which of the five dimensions have real data, from the inputs alone.

    * resume     — non-empty parsed resume text.
    * github     — verified GitHub metrics in the cached portfolio.
    * leetcode   — verified LeetCode OR Codeforces metrics (the DSA signal).
    * interview  — a practice-interview signal exists (see
                   interview_signal_service: practice sessions only).
    * assessment — no assessment data reaches scoring today: scoring runs once,
                   at apply time, before any online assessment, and nothing
                   re-scores afterwards. The flag is here for that later step.
    """
    return {
        "resume": bool((resume_text or "").strip()),
        "github": bool(_portfolio_part(portfolio_metrics, "github")),
        "leetcode": bool(
            _portfolio_part(portfolio_metrics, "leetcode")
            or _portfolio_part(portfolio_metrics, "codeforces")
        ),
        "interview": bool(mock_interview_signal),
        "assessment": bool(has_assessment_data),
    }


def _availability_text(available: Dict[str, bool]) -> str:
    lines = ["DATA AVAILABILITY (decided by the platform — final):"]
    for dim in _DIMENSIONS:
        lines.append(f"  {dim}: {'AVAILABLE' if available.get(dim) else 'UNAVAILABLE — score must be null'}")
    return "\n".join(lines) + "\n"


def parse_scoring_output(raw: str, available: Dict[str, bool]) -> JobScoringResult:
    """Strictly validate one model answer. Raises ScoringValidationError when
    it does not match the schema, or when an AVAILABLE dimension has no score
    (a scored composite would then silently drop that weight)."""
    raw = (raw or "").strip()
    raw = re.sub(r"^```json\s*", "", raw, flags=re.IGNORECASE)
    raw = re.sub(r"\s*```$", "", raw).strip()
    try:
        result = JobScoringResult.model_validate_json(raw)
    except ValidationError as exc:
        raise ScoringValidationError(f"Model output failed schema validation: {exc}") from exc
    # Interview and assessment numbers are always set in code (force_*_score), so the
    # model leaving them empty is not an error.
    missing = [d for d in _DIMENSIONS
               if d not in ("interview", "assessment")
               and available.get(d) and getattr(result.dimensions, d).score is None]
    if missing:
        raise ScoringValidationError(f"Model returned no score for available dimension(s): {', '.join(missing)}")
    return result


# ── Server-side enforcement ──────────────────────────────────────────

_PRACTICE_NOTE = "Practice AI interviews only (not an interview run by this company)."
_COMPANY_NOTE = "From this company's own AI interview for this job."
_INTERVIEW_NOTES = {"practice_average": _PRACTICE_NOTE, "company_interview": _COMPANY_NOTE}
_ASSESSMENT_NOTE = "From the candidate's completed online assessment for this job."


def force_assessment_score(
    result: JobScoringResult, assessment_signal: Optional[Dict[str, Any]]
) -> JobScoringResult:
    """The assessment number is never the model's. With a signal (a submitted OA) the
    score is the signal's score and the source is recorded; with none it is null,
    whatever the model returned. Rationale text is kept."""
    current = result.dimensions.assessment
    if assessment_signal and assessment_signal.get("score") is not None:
        score = int(round(max(0.0, min(100.0, float(assessment_signal["score"])))))
        forced = current.model_copy(update={"score": score, "source": assessment_signal.get("source")})
    else:
        forced = current.model_copy(update={"score": None, "source": None})
    dims = result.dimensions.model_copy(update={"assessment": forced})
    return result.model_copy(update={"dimensions": dims})


def force_interview_score(
    result: JobScoringResult, interview_signal: Optional[Dict[str, Any]]
) -> JobScoringResult:
    """The interview number is never the model's. With a signal (company interview or
    practice average) the score is the signal's score and the source is recorded; with
    none it is null, whatever the model returned. The model's rationale text is kept."""
    current = result.dimensions.interview
    if interview_signal and interview_signal.get("score") is not None:
        score = int(round(max(0.0, min(100.0, float(interview_signal["score"])))))
        forced = current.model_copy(update={"score": score, "source": interview_signal.get("source")})
    else:
        forced = current.model_copy(update={"score": None, "source": None})
    dims = result.dimensions.model_copy(update={"interview": forced})
    return result.model_copy(update={"dimensions": dims})


@dataclass(frozen=True)
class ScoringOutcome:
    result: JobScoringResult              # with unavailable dimensions forced to null
    weighted_composite: float             # recomputed here, over available dimensions only
    weight_coverage_pct: float            # sum of the ORIGINAL weights of available dimensions
    unavailable_dimensions: List[str]     # in _DIMENSIONS order
    coverage: float = 0.0                 # 0-1, weight of the dimensions that ended up scored (see composite_and_coverage)


def weight_coverage(weights: Dict[str, int], available: Dict[str, bool]) -> float:
    """Share of the recruiter's weighting that had data, as a percentage."""
    total = sum(max(0, int(weights.get(_WEIGHT_KEYS[d], 0) or 0)) for d in _DIMENSIONS)
    if total <= 0:
        return 0.0
    covered = sum(
        max(0, int(weights.get(_WEIGHT_KEYS[d], 0) or 0)) for d in _DIMENSIONS if available.get(d)
    )
    return round(covered * 100.0 / total, 2)


def finalize_scoring(
    result: JobScoringResult, weights: Dict[str, int], available: Dict[str, bool],
    interview_signal: Optional[Dict[str, Any]] = None,
    assessment_signal: Optional[Dict[str, Any]] = None,
) -> ScoringOutcome:
    """Apply the code's decision to the model's answer. Every unavailable
    dimension is forced to null with a fixed rationale — even if the model
    returned a number for it — and the composite is recomputed from the
    available dimensions only, with their weights renormalized to 100."""
    if available.get("interview") and interview_signal:
        result = force_interview_score(result, interview_signal)
    if available.get("assessment") and assessment_signal:
        result = force_assessment_score(result, assessment_signal)
    dims = result.dimensions.model_copy(deep=True)
    unavailable: List[str] = []
    for dim in _DIMENSIONS:
        current: DimensionScore = getattr(dims, dim)
        if not available.get(dim):
            unavailable.append(dim)
            setattr(dims, dim, DimensionScore(
                score=None,
                rationale="No data for this dimension — excluded from the score.",
                evidence=[],
            ))
        elif dim == "interview":
            # Say in the stored result where the interview number came from, whatever the
            # model wrote. Without a signal (older callers) it can only be practice data.
            source = (interview_signal or {}).get("source") or "practice_average"
            note = _INTERVIEW_NOTES.get(source, _PRACTICE_NOTE)
            rationale = current.rationale
            if not rationale.startswith(note):
                rationale = f"{note} {rationale}".strip()
            setattr(dims, dim, current.model_copy(update={
                "rationale": rationale,
                "source": source if interview_signal else current.source,
            }))
        elif dim == "assessment" and assessment_signal:
            # Same treatment for the assessment dimension: record its source in the stored result.
            rationale = current.rationale
            if not rationale.startswith(_ASSESSMENT_NOTE):
                rationale = f"{_ASSESSMENT_NOTE} {rationale}".strip()
            setattr(dims, dim, current.model_copy(update={
                "rationale": rationale, "source": assessment_signal.get("source"),
            }))
    enforced = result.model_copy(update={"dimensions": dims})
    scored = composite_and_coverage(dims, weights)
    return ScoringOutcome(
        result=enforced,
        weighted_composite=scored.composite,
        weight_coverage_pct=weight_coverage(weights, available),
        unavailable_dimensions=unavailable,
        coverage=scored.coverage,
    )


# ── Model call ───────────────────────────────────────────────────────

_TRANSIENT_TOKENS = ("429", "503", "504", "UNAVAILABLE", "RESOURCE_EXHAUSTED", "DEADLINE_EXCEEDED")


async def _generate_raw(client: genai.Client, contents: List[Any], config: Any) -> str:
    """One answer from the first model that responds. Falls through the model
    list only on transient errors (rate limit / unavailable / timeout)."""
    last_error: Optional[Exception] = None
    for model_name in _MODEL_CANDIDATES:
        try:
            logger.info("Job scoring with model: %s", model_name)
            response = await client.aio.models.generate_content(
                model=model_name, contents=contents, config=config,
            )
            return response.text or ""
        except Exception as exc:  # noqa: BLE001 — mirror resume_analyzer_agent fallback
            last_error = exc
            if any(tok in str(exc) for tok in _TRANSIENT_TOKENS):
                logger.warning("Model %s failed (%s) — trying next fallback…", model_name, type(exc).__name__)
                continue
            raise
    raise ValueError(f"Job scoring failed after all model fallbacks: {last_error}") from last_error


async def score_application(
    *,
    resume_text: str,
    portfolio_metrics: Dict[str, Any] | Any,
    prior_resume_audit: Dict[str, Any] | Any,
    job: Dict[str, Any],
    required_skills: List[str],
    weights: Dict[str, int],
    available: Dict[str, bool],
    mock_interview_signal: Optional[Dict[str, Any]] = None,
    assessment_signal: Optional[Dict[str, Any]] = None,
) -> JobScoringResult:
    """Run the job-scoped Gemini evaluation. ``available`` comes from
    ``available_dimensions`` and is passed to the model as a fixed fact.
    Raises RuntimeError (no API key), ScoringValidationError (invalid output
    twice), ValueError (every model failed), or the underlying SDK error.
    The caller must still run ``finalize_scoring`` on the result."""
    client = _get_client()

    weights_text = (
        "JOB WEIGHT CONFIG (how much each dimension matters for THIS job, sums to 100):\n"
        f"  Resume:     {weights.get('resume_weight', 0)}\n"
        f"  GitHub:     {weights.get('github_weight', 0)}\n"
        f"  LeetCode:   {weights.get('leetcode_weight', 0)}\n"
        f"  Interview:  {weights.get('interview_weight', 0)}\n"
        f"  Assessment: {weights.get('assessment_weight', 0)}\n"
    )
    jd_text = (
        "JOB DESCRIPTION\n"
        f"  Title: {job.get('title', '')}\n"
        f"  Domain: {job.get('domain', '')}\n"
        f"  Experience level: {job.get('experience_level', '')}\n"
        f"  Location: {job.get('location', '')}\n"
        f"  Required skills: {', '.join(required_skills) or '(none listed)'}\n\n"
        f"  Full description:\n{_truncate(job.get('description', ''), 6000)}\n"
    )

    def _as_json(obj: Any) -> str:
        if obj is None:
            return "null"
        if hasattr(obj, "model_dump_json"):
            return obj.model_dump_json()
        import json
        return json.dumps(obj, default=str)

    contents: List[Any] = [
        jd_text,
        weights_text,
        _availability_text(available),
        "CANDIDATE RESUME TEXT:\n" + _truncate(resume_text or "(no resume text on file)"),
        "CANDIDATE VERIFIED PORTFOLIO METRICS (GitHub / LeetCode / Codeforces) JSON:\n"
        + _as_json(portfolio_metrics),
        "PRIOR RESUME-AUTHENTICITY AUDIT JSON (context — not the JD-specific verdict):\n"
        + _as_json(prior_resume_audit),
    ]

    if mock_interview_signal and available.get("interview"):
        contents.append(interview_signal_text(mock_interview_signal))
    if assessment_signal and available.get("assessment"):
        contents.append(assessment_signal_text(assessment_signal))

    config = genai_types.GenerateContentConfig(
        system_instruction=SYSTEM_INSTRUCTION,
        response_mime_type="application/json",
        response_schema=_RESPONSE_SCHEMA,
        temperature=0.0,
        max_output_tokens=8192,
        http_options=genai_types.HttpOptions(timeout=60_000),
    )

    last_error: Optional[ScoringValidationError] = None
    for attempt in range(1, _MAX_VALIDATION_ATTEMPTS + 1):
        raw = await _generate_raw(client, contents, config)
        try:
            result = parse_scoring_output(raw, available)
            # The model writes only the rationales; numbers come from the data.
            result = force_interview_score(result, mock_interview_signal if available.get("interview") else None)
            return force_assessment_score(result, assessment_signal if available.get("assessment") else None)
        except ScoringValidationError as exc:
            last_error = exc
            logger.warning("Job scoring output invalid (attempt %d/%d): %s",
                           attempt, _MAX_VALIDATION_ATTEMPTS, exc)
    raise ScoringValidationError(
        f"Job scoring output invalid after {_MAX_VALIDATION_ATTEMPTS} attempts: {last_error}"
    ) from last_error


class CompositeResult(NamedTuple):
    composite: float      # 0-100, exactly what compute_weighted_composite returns
    coverage: float       # 0-1: weight of the scored dimensions / weight of all dimensions


def composite_and_coverage(
    dimensions: JobScoringDimensions, weights: Dict[str, int]
) -> CompositeResult:
    """The composite (unchanged computation) plus its coverage: the share of the job's total
    weight that sits on dimensions with a non-null score. 1.0 means every weighted dimension
    was scored; 0.6 means the composite rests on 60% of what the recruiter asked for."""
    total = sum(max(0, int(weights.get(_WEIGHT_KEYS[d], 0) or 0)) for d in _DIMENSIONS)
    scored = sum(
        max(0, int(weights.get(_WEIGHT_KEYS[d], 0) or 0))
        for d in _DIMENSIONS if getattr(dimensions, d).score is not None
    )
    coverage = round(scored / total, 4) if total > 0 else 0.0
    return CompositeResult(_composite(dimensions, weights), coverage)


def compute_weighted_composite(
    dimensions: JobScoringDimensions, weights: Dict[str, int]
) -> float:
    """sum(score_i * weight_i) / sum(weight_i) over dimensions that have a
    non-null score. Computed here (not trusted from the model) so the number
    is auditable and provably tied to THIS job's weights."""
    return _composite(dimensions, weights)


def _composite(dimensions: JobScoringDimensions, weights: Dict[str, int]) -> float:
    pairs = [
        (dimensions.resume.score, weights.get("resume_weight", 0)),
        (dimensions.github.score, weights.get("github_weight", 0)),
        (dimensions.leetcode.score, weights.get("leetcode_weight", 0)),
        (dimensions.interview.score, weights.get("interview_weight", 0)),
        (dimensions.assessment.score, weights.get("assessment_weight", 0)),
    ]
    num = 0.0
    denom = 0.0
    for score, w in pairs:
        if score is None or w <= 0:
            continue
        num += float(score) * float(w)
        denom += float(w)
    if denom <= 0:
        # Every weighted dimension is missing data — fall back to a plain
        # mean of whatever scored dimensions exist.
        scored = [d.score for d in (dimensions.resume, dimensions.github, dimensions.leetcode,
                                    dimensions.interview, dimensions.assessment)
                  if d.score is not None]
        return round(sum(scored) / len(scored), 2) if scored else 0.0
    return round(num / denom, 2)


# ── JD drafting (Gemini-assisted) ────────────────────────────────────

_JD_SYSTEM = (
    "You are an expert technical recruiter and copywriter. Given a short plain-text brief "
    "about a role, write a complete, well-structured job description in Markdown with these "
    "sections: a 2-3 sentence overview, 'Responsibilities' (5-8 bullets), 'Requirements' "
    "(5-8 bullets), and 'Nice to have' (3-5 bullets). Keep it concrete and free of fluff, "
    "buzzwords, and salary/benefit claims you were not given. Return ONLY the Markdown body — "
    "no title heading, no preamble, no code fences."
)


async def draft_job_description(
    *,
    brief: str,
    title: Optional[str] = None,
    domain: Optional[str] = None,
    experience_level: Optional[str] = None,
    location: Optional[str] = None,
    skills: Optional[List[str]] = None,
) -> str:
    client = _get_client()
    ctx_lines = [f"Brief: {brief}"]
    if title:
        ctx_lines.append(f"Role title: {title}")
    if domain:
        ctx_lines.append(f"Domain: {domain}")
    if experience_level:
        ctx_lines.append(f"Experience level: {experience_level}")
    if location:
        ctx_lines.append(f"Location: {location}")
    if skills:
        ctx_lines.append(f"Key skills: {', '.join(skills)}")

    config = genai_types.GenerateContentConfig(
        system_instruction=_JD_SYSTEM,
        temperature=0.4,
        max_output_tokens=2048,
        http_options=genai_types.HttpOptions(timeout=45_000),
    )
    last_error: Optional[Exception] = None
    for model_name in _MODEL_CANDIDATES:
        try:
            response = await client.aio.models.generate_content(
                model=model_name, contents=["\n".join(ctx_lines)], config=config,
            )
            text = (response.text or "").strip()
            text = re.sub(r"^```(?:markdown)?\s*", "", text, flags=re.IGNORECASE)
            text = re.sub(r"\s*```$", "", text).strip()
            if text:
                return text
            raise ValueError("Empty draft from model.")
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            logger.warning("JD draft model %s failed (%s) — next fallback…", model_name, type(exc).__name__)
            continue
    raise ValueError(f"JD drafting failed after all model fallbacks: {last_error}") from last_error
