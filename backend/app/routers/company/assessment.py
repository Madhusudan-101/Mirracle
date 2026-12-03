"""Company Online Assessment router.

  GET    /company/oa/problems                                   problem library: the platform's validated
                                                                problems + this company's own (?include_drafts)
  GET    /company/oa/problems/{problem_id}                      preview one problem (full detail for an owner)
  (create / edit / clone / delete of company problems: routers/company/oa_problems.py)
  GET    /company/jobs/{job}/drives/{drive}/assessment          current definition (null if none)
  PUT    /company/jobs/{job}/drives/{drive}/assessment          create / replace (locked once anyone started)
  DELETE /company/jobs/{job}/drives/{drive}/assessment          remove (locked once anyone started)
  POST   /company/jobs/{job}/drives/{drive}/assessment/invites  invite applicants (idempotent)
  GET    /company/jobs/{job}/drives/{drive}/assessment/invites
  POST   /company/jobs/{job}/drives/{drive}/assessment/invites/{application_id}/resend
  DELETE /company/jobs/{job}/drives/{drive}/assessment/invites/{application_id}   revoke
  POST   /company/jobs/{job}/drives/{drive}/assessment/remind   remind invited, not-started
  GET    /company/jobs/{job}/drives/{drive}/assessment/results  scoreboard
  GET    /company/jobs/{job}/drives/{drive}/assessment/results/{application_id}  one candidate in full

Everything is scoped to the caller's own company through the job. The OA window
itself stays on the drive (existing drive update endpoint) — only the test
content, invites and results live here. Shortlisting remains a manual action.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from ...crud import (
    get_company_by_owner_id,
    get_job,
    get_profiles_basic,
    get_profiles_college_map,
    list_applications_for_job,
    list_drives_for_job,
)
from ...deps import db_client, require_company_role
from ...services.candidate import oa_judge, oa_similarity, oa_snapshots
from ...services.candidate.oa_bank import template_sections
from ...services.notifications import oa_emails
from ..candidate.assessment import _first, _parse_ts, format_args, problem_for, provision_template

log = logging.getLogger(__name__)
router = APIRouter(prefix="/company", tags=["company-oa"])

MAX_SECTIONS = 12
MAX_QUESTIONS_PER_SECTION = 10
FLAG_TAB_SWITCHES = 3
TEMPLATES = ("coding", "analytics", "aptitude")


# ── Schemas ─────────────────────────────────────────────────────────

class McqIn(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    prompt: str = Field(min_length=1, max_length=5000)
    options: List[str] = Field(min_length=2, max_length=8)
    correct_option: int = Field(ge=0)
    points: int = Field(default=10, ge=0, le=1000)


MAX_POOL = 10


class QuestionIn(BaseModel):
    problem_id: Optional[str] = None
    # A pool: each candidate is given one of these problems (drawn per candidate, stable).
    problem_ids: Optional[List[str]] = Field(default=None, min_length=2, max_length=MAX_POOL)
    points: Optional[int] = Field(default=None, ge=0, le=1000)
    mcq: Optional[McqIn] = None


class SectionIn(BaseModel):
    title: str = Field(min_length=1, max_length=120)
    kind: str = Field(pattern="^(coding|sql|mcq)$")
    duration_minutes: int = Field(ge=1, le=240)
    questions: List[QuestionIn] = Field(min_length=1, max_length=MAX_QUESTIONS_PER_SECTION)


class AssessmentIn(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    invite_mode: str = Field(default="invited", pattern="^(all|invited)$")
    # Webcam snapshots during the test. 'required' blocks starting without agreeing to the camera.
    webcam_mode: str = Field(default="off", pattern="^(off|optional|required)$")
    # Multiple-display check before the test. 'required' blocks a candidate whose browser reports more than one.
    monitor_mode: str = Field(default="off", pattern="^(off|optional|required)$")
    template: Optional[str] = Field(default=None, pattern="^(coding|analytics|aptitude)$")
    sections: Optional[List[SectionIn]] = Field(default=None, max_length=MAX_SECTIONS)


class InviteIn(BaseModel):
    application_ids: Optional[List[str]] = None
    all: bool = False


# ── Helpers ─────────────────────────────────────────────────────────

def _company(user: dict) -> dict:
    c = get_company_by_owner_id(user["id"])
    if not c:
        raise HTTPException(status_code=404, detail="Company profile not found. Please complete onboarding.")
    return c


def _owned_drive(job_id: str, drive_id: str, user: dict) -> tuple[dict, dict]:
    company = _company(user)
    job = get_job(job_id)
    if not job or job["company_id"] != company["id"]:
        raise HTTPException(status_code=404, detail="Job not found.")
    drive = next((d for d in list_drives_for_job(job_id) if d["id"] == drive_id), None)
    if not drive:
        raise HTTPException(status_code=404, detail="Drive not found.")
    return job, drive


def _assessment(drive: dict) -> Optional[dict]:
    return _first(db_client.table("oa_assessments").select("*").eq("drive_id", drive["id"]).limit(1).execute())


def _need_assessment(drive: dict) -> dict:
    a = _assessment(drive)
    if not a:
        raise HTTPException(status_code=404, detail="Create the assessment first.")
    return a


def _attempts(assessment_id: str) -> List[dict]:
    return db_client.table("oa_attempts").select("*").eq("assessment_id", assessment_id).execute().data or []


def _locked(assessment_id: str) -> bool:
    return bool(_attempts(assessment_id))


def _definition(assessment: dict) -> Dict[str, Any]:
    sections = (
        db_client.table("oa_sections").select("*").eq("assessment_id", assessment["id"])
        .order("position", desc=False).execute().data or []
    )
    questions = (
        db_client.table("oa_questions").select("*").in_("section_id", [s["id"] for s in sections]).order(
            "position", desc=False).execute().data
        if sections else []
    )
    by_sec: Dict[str, List[dict]] = {}
    for q in questions:
        by_sec.setdefault(q["section_id"], []).append(q)
    invites = db_client.table("oa_invites").select("status").eq("assessment_id", assessment["id"]).execute().data or []
    attempts = _attempts(assessment["id"])
    return {
        "id": assessment["id"],
        "title": assessment["title"],
        "invite_mode": assessment.get("invite_mode", "invited"),
        "webcam_mode": assessment.get("webcam_mode") or "off",
        "monitor_mode": assessment.get("monitor_mode") or "off",
        "locked": bool(attempts),
        "coding_enabled": oa_judge.judge_enabled(),
        "stats": {
            "invited": sum(1 for i in invites if i["status"] == "invited"),
            "started": len(attempts),
            "submitted": sum(1 for a in attempts if a["status"] == "submitted"),
        },
        "total_duration_minutes": sum(int(s["duration_minutes"]) for s in sections),
        "sections": [
            {
                "position": s["position"], "title": s["title"], "kind": s["kind"],
                "duration_minutes": int(s["duration_minutes"]),
                "questions": [
                    {"position": q["position"], "qtype": q["qtype"], "title": q["title"],
                     "points": int(q["points"]), "problem_id": q.get("problem_id"),
                     "problem_ids": q.get("problem_pool") or None}
                    for q in by_sec.get(s["id"], [])
                ],
            }
            for s in sections
        ],
    }


# ── Problem access ──────────────────────────────────────────────────
# A company sees the platform library (company_id NULL) and its OWN problems —
# never another company's. "Not visible" and "doesn't exist" look the same (404 /
# "Unknown problem"), so one company can't probe for another's problem ids.

def can_see_problem(problem: Optional[dict], company_id: str) -> bool:
    return bool(problem) and (problem.get("company_id") is None or problem.get("company_id") == company_id)


def is_usable_problem(problem: dict) -> bool:
    """Selectable for an assessment: active, validated and (lifecycle) status 'validated'."""
    return bool(problem.get("active")) and bool(problem.get("validated")) and problem.get("status", "validated") == "validated"


def owner_view(p: dict) -> Dict[str, Any]:
    """Everything an OWNING company may see about its problem, hidden tests and
    reference solutions included. Never used for a platform problem or for candidates."""
    tests = db_client.table("oa_problem_tests").select("position, args, expected, is_visible, weight") \
        .eq("problem_id", p["id"]).order("position", desc=False).execute().data or []
    solutions = db_client.table("oa_problem_solutions").select("language, source") \
        .eq("problem_id", p["id"]).execute().data or []
    return {
        "id": p["id"], "title": p["title"], "difficulty": p.get("difficulty"), "topics": p.get("topics") or [],
        "statement_html": p["statement_html"], "constraints_html": p.get("constraints_html") or "",
        "function_name": p["function_name"], "params": p.get("params") or [],
        "compare": p.get("compare") or "exact", "languages": p.get("languages") or [],
        "owner": "company", "status": p.get("status") or "draft", "active": bool(p.get("active")),
        "visibility": p.get("visibility") or "private", "cloned_from": p.get("cloned_from"),
        "time_limit_ms": p.get("time_limit_ms"), "memory_mb": p.get("memory_mb"),
        "validation_report": p.get("validation_report"),
        "tests": [{"position": t["position"], "args": t["args"], "expected": t["expected"],
                   "is_visible": bool(t["is_visible"]),
                   "weight": float(t["weight"]) if t.get("weight") is not None else (0.0 if t["is_visible"] else 1.0)}
                  for t in tests],
        "reference_solutions": {r["language"]: r["source"] for r in solutions},
        "examples": [{"input": format_args(p.get("params") or [], t["args"]), "expected": t["expected"]}
                     for t in tests if t["is_visible"]],
        "hidden_test_count": sum(1 for t in tests if not t["is_visible"]),
    }


def _validate_and_build(sections: List[SectionIn], company_id: str) -> List[dict]:
    """Turn the request into insertable rows, checking every library problem:
    it must be the platform's or this company's own, active and validated."""
    wanted = {q.problem_id for s in sections for q in s.questions if q.problem_id}
    wanted |= {pid for s in sections for q in s.questions for pid in (q.problem_ids or [])}
    problems = {}
    if wanted:
        rows = db_client.table("oa_problems") \
            .select("id, title, statement_html, active, validated, status, company_id") \
            .in_("id", list(wanted)).execute().data or []
        problems = {r["id"]: r for r in rows if can_see_problem(r, company_id)}
    out = []
    for s in sections:
        qs = []
        for i, q in enumerate(s.questions, start=1):
            if sum(bool(x) for x in (q.problem_id, q.problem_ids, q.mcq)) != 1:
                raise HTTPException(status_code=422, detail=f"Question {i} in '{s.title}' needs exactly one of problem_id, problem_ids or mcq.")
            if q.problem_ids:
                if s.kind == "mcq":
                    raise HTTPException(status_code=422, detail=f"'{s.title}' is a multiple-choice section; coding problems go in a coding/SQL section.")
                pool = list(dict.fromkeys(q.problem_ids))
                if len(pool) != len(q.problem_ids):
                    raise HTTPException(status_code=422, detail=f"Question {i} in '{s.title}': a pool can't list the same problem twice.")
                for pid in pool:
                    p = problems.get(pid)
                    if not p or not p["active"]:
                        raise HTTPException(status_code=422, detail=f"Unknown problem '{pid}'.")
                    if not is_usable_problem(p):
                        raise HTTPException(status_code=422, detail=f"Problem '{pid}' hasn't been validated yet.")
                first = problems[pool[0]]
                qs.append({"position": i, "qtype": "coding", "title": f"{first['title']} (pool of {len(pool)})"[:200],
                           "prompt": first["statement_html"], "problem_id": first["id"], "problem_pool": pool,
                           "points": q.points if q.points is not None else 100})
            elif q.problem_id:
                if s.kind == "mcq":
                    raise HTTPException(status_code=422, detail=f"'{s.title}' is a multiple-choice section; coding problems go in a coding/SQL section.")
                p = problems.get(q.problem_id)
                if not p or not p["active"]:
                    raise HTTPException(status_code=422, detail=f"Unknown problem '{q.problem_id}'.")
                if not is_usable_problem(p):
                    raise HTTPException(status_code=422, detail=f"Problem '{q.problem_id}' hasn't been validated yet.")
                qs.append({"position": i, "qtype": "coding", "title": p["title"], "prompt": p["statement_html"],
                           "problem_id": p["id"], "points": q.points if q.points is not None else 100})
            else:
                if s.kind != "mcq":
                    raise HTTPException(status_code=422, detail=f"'{s.title}' is a coding section; multiple-choice questions go in an MCQ section.")
                m = q.mcq
                if m.correct_option >= len(m.options):
                    raise HTTPException(status_code=422, detail=f"Question {i} in '{s.title}': correct_option is out of range.")
                qs.append({"position": i, "qtype": "mcq", "title": m.title, "prompt": m.prompt, "options": m.options,
                           "correct_option": m.correct_option, "points": q.points if q.points is not None else m.points})
        out.append({"title": s.title, "kind": s.kind, "duration_minutes": s.duration_minutes, "questions": qs})
    return out


# ── Problem library ─────────────────────────────────────────────────

@router.get("/oa/problems")
def list_problems(
    q: Optional[str] = Query(default=None, max_length=100),
    difficulty: Optional[str] = Query(default=None, pattern="^(Easy|Medium|Hard)$"),
    topic: Optional[str] = Query(default=None, max_length=80),
    limit: int = Query(default=100, ge=1, le=300),
    include_drafts: bool = Query(default=False),
    mine: bool = Query(default=False),
    current_user: dict = Depends(require_company_role),
) -> List[Dict[str, Any]]:
    """Validated platform problems + this company's own validated problems.
    include_drafts=true adds the company's own drafts / rejected ones (authoring
    screen); mine=true limits the list to the company's own. Another company's
    problems never appear."""
    company = _company(current_user)
    rows = db_client.table("oa_problems") \
        .select("id, title, difficulty, topics, languages, company_id, status, validated, active, cloned_from") \
        .eq("active", True).order("title", desc=False).execute().data or []
    needle = (q or "").strip().lower()
    out = []
    for r in rows:
        own = r.get("company_id") == company["id"]
        if not can_see_problem(r, company["id"]) or (mine and not own):
            continue
        if not is_usable_problem(r) and not (own and include_drafts):
            continue
        if needle and needle not in r["title"].lower() and needle not in r["id"]:
            continue
        if (difficulty and r.get("difficulty") != difficulty) or (topic and topic not in (r.get("topics") or [])):
            continue
        out.append({
            "id": r["id"], "title": r["title"], "difficulty": r.get("difficulty"), "topics": r.get("topics") or [],
            "languages": r.get("languages") or [], "owner": "company" if own else "platform",
            "status": r.get("status") or ("validated" if r.get("validated") else "draft"),
            "cloned_from": r.get("cloned_from"),
        })
    return out[:limit]


@router.get("/oa/problems/{problem_id}")
def problem_preview(problem_id: str, current_user: dict = Depends(require_company_role)) -> Dict[str, Any]:
    company = _company(current_user)
    p = _first(db_client.table("oa_problems").select("*").eq("id", problem_id).limit(1).execute())
    if not can_see_problem(p, company["id"]):
        raise HTTPException(status_code=404, detail="Problem not found.")
    if p.get("company_id") == company["id"]:
        return owner_view(p)        # the owner sees its hidden tests, solutions and report
    if not p.get("active"):
        raise HTTPException(status_code=404, detail="Problem not found.")
    tests = db_client.table("oa_problem_tests").select("position, args, expected, is_visible") \
        .eq("problem_id", problem_id).order("position", desc=False).execute().data or []
    return {
        "id": p["id"], "title": p["title"], "difficulty": p.get("difficulty"), "topics": p.get("topics") or [],
        "statement_html": p["statement_html"], "constraints_html": p.get("constraints_html") or "",
        "languages": p.get("languages") or [],
        "examples": [{"input": format_args(p.get("params") or [], t["args"]), "expected": t["expected"]}
                     for t in tests if t["is_visible"]],
        "hidden_test_count": sum(1 for t in tests if not t["is_visible"]),
        "owner": "platform",
        "status": p.get("status") or ("validated" if p.get("validated") else "draft"),
    }


# ── Assessment definition ───────────────────────────────────────────

_BASE = "/jobs/{job_id}/drives/{drive_id}/assessment"


@router.get(_BASE)
def get_assessment(job_id: str, drive_id: str, current_user: dict = Depends(require_company_role)) -> Optional[Dict[str, Any]]:
    _, drive = _owned_drive(job_id, drive_id, current_user)
    a = _assessment(drive)
    return _definition(a) if a else None


@router.put(_BASE)
def put_assessment(
    job_id: str, drive_id: str, body: AssessmentIn,
    current_user: dict = Depends(require_company_role),
) -> Dict[str, Any]:
    job, drive = _owned_drive(job_id, drive_id, current_user)
    if bool(body.template) == bool(body.sections):
        raise HTTPException(status_code=422, detail="Provide either a template or a list of sections.")
    built = _validate_and_build(body.sections, job["company_id"]) if body.sections else None

    existing = _assessment(drive)
    if existing and _locked(existing["id"]):
        raise HTTPException(
            status_code=409,
            detail="Candidates have already started this assessment, so it can no longer be changed.",
        )

    if existing:
        db_client.table("oa_sections").delete().eq("assessment_id", existing["id"]).execute()
        db_client.table("oa_assessments").update(
            {"title": body.title, "invite_mode": body.invite_mode, "webcam_mode": body.webcam_mode,
             "monitor_mode": body.monitor_mode}
        ).eq("id", existing["id"]).execute()
        assessment = {**existing, "title": body.title, "invite_mode": body.invite_mode,
                      "webcam_mode": body.webcam_mode, "monitor_mode": body.monitor_mode}
    else:
        assessment = _first(
            db_client.table("oa_assessments").insert({
                "drive_id": drive["id"], "title": body.title, "invite_mode": body.invite_mode,
                "webcam_mode": body.webcam_mode, "monitor_mode": body.monitor_mode, "created_by": current_user["id"],
            }).execute()
        )
    try:
        if body.template:
            provision_template(assessment["id"], body.template)
        else:
            for pos, sec in enumerate(built, start=1):
                row = _first(db_client.table("oa_sections").insert({
                    "assessment_id": assessment["id"], "position": pos, "title": sec["title"],
                    "kind": sec["kind"], "duration_minutes": sec["duration_minutes"],
                }).execute())
                db_client.table("oa_questions").insert(
                    [{"section_id": row["id"], **q} for q in sec["questions"]]
                ).execute()
    except Exception:
        # Don't leave a half-written definition behind.
        db_client.table("oa_sections").delete().eq("assessment_id", assessment["id"]).execute()
        raise
    return _definition(assessment)


@router.delete(_BASE, status_code=204)
def delete_assessment(job_id: str, drive_id: str, current_user: dict = Depends(require_company_role)) -> None:
    _, drive = _owned_drive(job_id, drive_id, current_user)
    a = _need_assessment(drive)
    if _locked(a["id"]):
        raise HTTPException(status_code=409, detail="Candidates have already started this assessment.")
    db_client.table("oa_assessments").delete().eq("id", a["id"]).execute()


# ── Invites ─────────────────────────────────────────────────────────

def _drive_applications(job: dict, drive: dict) -> List[dict]:
    """Non-rejected applications from students at the drive's college."""
    apps = [a for a in list_applications_for_job(job["id"]) if a["status"] != "rejected"]
    colleges = get_profiles_college_map([a["student_id"] for a in apps])
    return [a for a in apps if colleges.get(a["student_id"]) == drive["college_id"]]


def _window(drive: dict) -> tuple[Optional[str], Optional[str]]:
    return (
        str(drive["oa_window_start"]) if drive.get("oa_window_start") else None,
        str(drive["oa_window_end"]) if drive.get("oa_window_end") else None,
    )


@router.post(_BASE + "/invites")
def invite(
    job_id: str, drive_id: str, body: InviteIn,
    current_user: dict = Depends(require_company_role),
) -> Dict[str, Any]:
    job, drive = _owned_drive(job_id, drive_id, current_user)
    assessment = _need_assessment(drive)
    if not (body.all or body.application_ids):
        raise HTTPException(status_code=422, detail="Choose applicants to invite.")
    pool = {a["id"]: a for a in _drive_applications(job, drive)}
    targets = list(pool) if body.all else list(dict.fromkeys(body.application_ids or []))
    not_eligible = [t for t in targets if t not in pool]
    targets = [t for t in targets if t in pool]

    current = {
        r["application_id"]: r
        for r in db_client.table("oa_invites").select("*").eq("assessment_id", assessment["id"]).execute().data or []
    }
    start, end = _window(drive)
    result = {"invited": 0, "already_invited": 0, "not_eligible": len(not_eligible),
              "email": {"sent": 0, "skipped": 0, "failed": 0}}
    for app_id in targets:
        row = current.get(app_id)
        if row and row["status"] == "invited":
            result["already_invited"] += 1
            continue
        if row:
            db_client.table("oa_invites").update({"status": "invited", "invited_by": current_user["id"]}) \
                .eq("id", row["id"]).execute()
        else:
            db_client.table("oa_invites").insert({
                "application_id": app_id, "assessment_id": assessment["id"], "invited_by": current_user["id"],
            }).execute()
        status = oa_emails.send_invite(app_id, start, end)
        db_client.table("oa_invites").update(
            {"email_status": status, "last_emailed_at": datetime.now(timezone.utc).isoformat()}
        ).eq("application_id", app_id).eq("assessment_id", assessment["id"]).execute()
        result["invited"] += 1
        result["email"][status] += 1
    return result


@router.get(_BASE + "/invites")
def list_invites(job_id: str, drive_id: str, current_user: dict = Depends(require_company_role)) -> List[Dict[str, Any]]:
    job, drive = _owned_drive(job_id, drive_id, current_user)
    assessment = _need_assessment(drive)
    invites = {
        r["application_id"]: r
        for r in db_client.table("oa_invites").select("*").eq("assessment_id", assessment["id"]).execute().data or []
    }
    attempts = {a["application_id"]: a for a in _attempts(assessment["id"])}
    apps = _drive_applications(job, drive)
    people = get_profiles_basic([a["student_id"] for a in apps])
    out = []
    for a in apps:
        inv, att, p = invites.get(a["id"]), attempts.get(a["id"]), people.get(a["student_id"], {})
        out.append({
            "application_id": a["id"],
            "name": p.get("name") or " ".join(x for x in [p.get("first_name"), p.get("last_name")] if x) or "Candidate",
            "email": p.get("email"),
            "invited": bool(inv and inv["status"] == "invited"),
            "email_status": (inv or {}).get("email_status"),
            "attempt": (att["status"] if att else None),
        })
    return out


@router.post(_BASE + "/invites/{application_id}/resend")
def resend_invite(
    job_id: str, drive_id: str, application_id: str,
    current_user: dict = Depends(require_company_role),
) -> Dict[str, str]:
    _, drive = _owned_drive(job_id, drive_id, current_user)
    assessment = _need_assessment(drive)
    inv = _first(db_client.table("oa_invites").select("*").eq("application_id", application_id)
                 .eq("assessment_id", assessment["id"]).limit(1).execute())
    if not inv or inv["status"] != "invited":
        raise HTTPException(status_code=404, detail="That applicant hasn't been invited.")
    start, end = _window(drive)
    status = oa_emails.send_invite(application_id, start, end, reminder=True)
    db_client.table("oa_invites").update(
        {"email_status": status, "last_emailed_at": datetime.now(timezone.utc).isoformat()}
    ).eq("id", inv["id"]).execute()
    return {"email": status}


@router.delete(_BASE + "/invites/{application_id}", status_code=204)
def revoke_invite(
    job_id: str, drive_id: str, application_id: str,
    current_user: dict = Depends(require_company_role),
) -> None:
    _, drive = _owned_drive(job_id, drive_id, current_user)
    assessment = _need_assessment(drive)
    if _first(db_client.table("oa_attempts").select("id").eq("application_id", application_id).limit(1).execute()):
        raise HTTPException(status_code=409, detail="This candidate has already started.")
    db_client.table("oa_invites").update({"status": "revoked"}) \
        .eq("application_id", application_id).eq("assessment_id", assessment["id"]).execute()


@router.post(_BASE + "/remind")
def remind(job_id: str, drive_id: str, current_user: dict = Depends(require_company_role)) -> Dict[str, int]:
    _, drive = _owned_drive(job_id, drive_id, current_user)
    assessment = _need_assessment(drive)
    started = {a["application_id"] for a in _attempts(assessment["id"])}
    invites = db_client.table("oa_invites").select("*").eq("assessment_id", assessment["id"]) \
        .eq("status", "invited").execute().data or []
    start, end = _window(drive)
    counts = {"sent": 0, "skipped": 0, "failed": 0}
    for inv in invites:
        if inv["application_id"] in started:
            continue
        counts[oa_emails.send_invite(inv["application_id"], start, end, reminder=True)] += 1
        db_client.table("oa_invites").update({"last_emailed_at": datetime.now(timezone.utc).isoformat()}) \
            .eq("id", inv["id"]).execute()
    return counts


# ── Results ─────────────────────────────────────────────────────────

def _row(app_id: str, inv: Optional[dict], att: Optional[dict], person: dict) -> Dict[str, Any]:
    started = _parse_ts(att["started_at"]) if att else None
    done = _parse_ts(att.get("submitted_at")) if att and att.get("submitted_at") else None
    score, mx = (float(att["score"]), float(att["max_score"])) if att and att.get("score") is not None else (None, None)
    tabs = int(att.get("tab_switches") or 0) if att else 0
    return {
        "application_id": app_id,
        "name": person.get("name") or " ".join(x for x in [person.get("first_name"), person.get("last_name")] if x) or "Candidate",
        "email": person.get("email"),
        "invited": bool(inv and inv["status"] == "invited"),
        "state": "not_started" if not att else att["status"],
        "score": score, "max_score": mx,
        "percent": round(100 * score / mx, 1) if score is not None and mx else None,
        "started_at": str(att["started_at"]) if att else None,
        "submitted_at": str(att["submitted_at"]) if att and att.get("submitted_at") else None,
        "time_taken_seconds": int((done - started).total_seconds()) if started and done else None,
        "tab_switches": tabs,
        "fullscreen_exits": int(att.get("fullscreen_exits") or 0) if att else 0,
        "paste_events": int(att.get("paste_events") or 0) if att else 0,
        "snapshots": int(att.get("snapshots_taken") or 0) if att else 0,
        "snapshots_no_face": int(att.get("snapshots_no_face") or 0) if att else 0,
        "snapshots_multi_face": int(att.get("snapshots_multi_face") or 0) if att else 0,
        "webcam_mode": (att.get("webcam_mode") or "off") if att else "off",
        "webcam_consented": bool(att and att.get("webcam_consent_at")),
        "flagged": tabs > FLAG_TAB_SWITCHES,
    }


@router.get(_BASE + "/results")
def results(job_id: str, drive_id: str, current_user: dict = Depends(require_company_role)) -> Dict[str, Any]:
    job, drive = _owned_drive(job_id, drive_id, current_user)
    assessment = _need_assessment(drive)
    invites = {r["application_id"]: r for r in
               db_client.table("oa_invites").select("*").eq("assessment_id", assessment["id"]).execute().data or []}
    attempts = {a["application_id"]: a for a in _attempts(assessment["id"])}
    ids = set(attempts) | {k for k, v in invites.items() if v["status"] == "invited"}
    apps = {a["id"]: a for a in list_applications_for_job(job_id) if a["id"] in ids}
    people = get_profiles_basic([a["student_id"] for a in apps.values()])
    rows = [_row(i, invites.get(i), attempts.get(i), people.get(apps[i]["student_id"], {})) for i in apps]
    ratings = _ratings([a["id"] for a in attempts.values()])
    for r in rows:
        att = attempts.get(r["application_id"])
        r["rating"] = ratings.get(att["id"]) if att else None
    given = [r["rating"] for r in rows if r["rating"] is not None]
    scored = [r["percent"] for r in rows if r["percent"] is not None]
    return {
        "rows": rows,
        "stats": {
            "invited": sum(1 for r in rows if r["invited"]),
            "started": sum(1 for r in rows if r["state"] != "not_started"),
            "submitted": sum(1 for r in rows if r["state"] == "submitted"),
            "average_percent": round(sum(scored) / len(scored), 1) if scored else None,
            "flagged": sum(1 for r in rows if r["flagged"]),
            "average_rating": round(sum(given) / len(given), 1) if given else None,
            "feedback_count": len(given),
        },
    }


@router.get(_BASE + "/results/{application_id}")
def result_detail(
    job_id: str, drive_id: str, application_id: str,
    current_user: dict = Depends(require_company_role),
) -> Dict[str, Any]:
    job, drive = _owned_drive(job_id, drive_id, current_user)
    assessment = _need_assessment(drive)
    app = next((a for a in list_applications_for_job(job_id) if a["id"] == application_id), None)
    attempt = _first(db_client.table("oa_attempts").select("*").eq("application_id", application_id)
                     .eq("assessment_id", assessment["id"]).limit(1).execute())
    if not app or not attempt:
        raise HTTPException(status_code=404, detail="No attempt found for that applicant.")
    inv = _first(db_client.table("oa_invites").select("*").eq("application_id", application_id)
                 .eq("assessment_id", assessment["id"]).limit(1).execute())
    person = get_profiles_basic([app["student_id"]]).get(app["student_id"], {})

    definition = _definition(assessment)
    sections = db_client.table("oa_sections").select("id, position").eq("assessment_id", assessment["id"]).execute().data or []
    questions = db_client.table("oa_questions").select("*").in_("section_id", [s["id"] for s in sections]).execute().data or []
    sec_pos = {s["id"]: s["position"] for s in sections}
    answers = {a["question_id"]: a for a in
               db_client.table("oa_answers").select("*").eq("attempt_id", attempt["id"]).execute().data or []}
    subs = db_client.table("oa_submissions").select("*").eq("attempt_id", attempt["id"]) \
        .order("created_at", desc=False).execute().data or []
    by_q: Dict[str, List[dict]] = {}
    for s in subs:
        by_q.setdefault(s["question_id"], []).append(s)

    drawn = {q["id"]: problem_for(attempt, q) for q in questions if q["qtype"] == "coding" and q.get("problem_id")}
    titles = {p["id"]: p["title"] for p in (
        db_client.table("oa_problems").select("id, title").in_("id", list(set(drawn.values()))).execute().data or []
    )} if drawn else {}
    detail_qs = []
    for q in sorted(questions, key=lambda x: (sec_pos.get(x["section_id"], 0), x["position"])):
        ans = answers.get(q["id"]) or {}
        entry: Dict[str, Any] = {
            "section": sec_pos.get(q["section_id"]), "position": q["position"], "qtype": q["qtype"],
            "title": titles.get(drawn.get(q["id"])) or q["title"], "points": int(q["points"]),
        }
        if q["id"] in drawn:
            entry["problem_id"] = drawn[q["id"]]          # the problem THIS candidate was given
        if q["qtype"] == "mcq":
            chosen = ans.get("answer")
            entry.update({
                "options": q.get("options"), "correct_option": q.get("correct_option"),
                "chosen_option": int(chosen) if chosen not in (None, "") and str(chosen).isdigit() else None,
            })
        else:
            qs = by_q.get(q["id"], [])
            best = max(qs, key=lambda s: float(s["score"])) if qs else None
            entry.update({
                "best_score": float(best["score"]) if best else 0.0,
                "draft": {"language": ans.get("language"), "source": ans.get("answer")} if ans.get("answer") else None,
                "submissions": [
                    {"id": s["id"], "language": s["language"], "verdict": s["verdict"], "passed": s["passed"],
                     "total": s["total"], "score": float(s["score"]), "created_at": str(s["created_at"]),
                     "source": s["source"]}
                    for s in qs
                ],
            })
        detail_qs.append(entry)

    return {
        "candidate": _row(application_id, inv, attempt, person),
        "assessment_title": assessment["title"],
        "questions": detail_qs,
        "section_titles": {s["position"]: s["title"] for s in definition["sections"]},
        "events": _timeline(attempt, questions, sec_pos),
        "feedback": _feedback(attempt["id"]),
        "details": attempt.get("candidate_details"),
        "details_confirmed_at": str(attempt["details_confirmed_at"]) if attempt.get("details_confirmed_at") else None,
        "precheck": attempt.get("precheck"),
        "monitor_mode": assessment.get("monitor_mode") or "off",
    }


def _ratings(attempt_ids: List[str]) -> Dict[str, int]:
    out: Dict[str, int] = {}
    for chunk in _chunks(attempt_ids):
        for r in db_client.table("oa_feedback").select("attempt_id, rating").in_("attempt_id", chunk).execute().data or []:
            out[r["attempt_id"]] = int(r["rating"])
    return out


def _feedback(attempt_id: str) -> Optional[Dict[str, Any]]:
    row = _first(db_client.table("oa_feedback").select("rating, comment, created_at, updated_at")
                 .eq("attempt_id", attempt_id).limit(1).execute())
    if not row:
        return None
    return {"rating": int(row["rating"]), "comment": row.get("comment"),
            "at": str(row.get("updated_at") or row.get("created_at") or "")}


MAX_TIMELINE_EVENTS = 2000


def _timeline(attempt: dict, questions: List[dict], sec_pos: Dict[str, int]) -> Dict[str, Any]:
    """The attempt's integrity events in order, each placed on the clock and on a question."""
    rows = (
        db_client.table("oa_events").select("type, question_id, occurred_at, meta")
        .eq("attempt_id", attempt["id"]).order("occurred_at", desc=False).limit(MAX_TIMELINE_EVENTS)
        .execute().data or []
    )
    where = {q["id"]: {"section": sec_pos.get(q["section_id"]), "position": q["position"], "title": q["title"]}
             for q in questions}
    started = _parse_ts(attempt["started_at"])
    items: List[Dict[str, Any]] = []
    counts: Dict[str, int] = {}
    largest_paste = 0
    for r in rows:
        at = _parse_ts(r["occurred_at"])
        meta = r.get("meta") or {}
        counts[r["type"]] = counts.get(r["type"], 0) + 1
        if r["type"] == "paste":
            largest_paste = max(largest_paste, int(meta.get("length") or 0))
        items.append({
            "type": r["type"], "at": str(r["occurred_at"]),
            "offset_seconds": max(0, int((at - started).total_seconds())) if at and started else None,
            "question": where.get(r.get("question_id")), "detail": meta,
        })
    return {"items": items, "counts": counts, "largest_paste": largest_paste,
            "logged": int(attempt.get("events_logged") or 0), "capped": len(rows) >= MAX_TIMELINE_EVENTS}


# ── Code similarity ─────────────────────────────────────────────────

SIMILARITY_NOTE = (
    "Similarity is evidence to review, not proof. Short or textbook solutions converge honestly, "
    "so shared fingerprints are weighted by how rare they are across this drive, and the starter code "
    "is ignored. Open the side-by-side view before acting on a flag."
)
MAX_COMPARED_PER_QUESTION = 1500


def _chunks(items: List[str], n: int = 100) -> List[List[str]]:
    return [items[i:i + n] for i in range(0, len(items), n)]


def _display_name(person: dict) -> str:
    return person.get("name") or " ".join(x for x in [person.get("first_name"), person.get("last_name")] if x) or "Candidate"


def _similarity_inputs(job_id: str, assessment: dict) -> Dict[str, Any]:
    """Each candidate's final code per coding question, ready to compare."""
    attempts = {a["id"]: a for a in _attempts(assessment["id"])}
    sections = db_client.table("oa_sections").select("id, position").eq("assessment_id", assessment["id"]).execute().data or []
    sec_pos = {x["id"]: x["position"] for x in sections}
    questions = [q for q in (db_client.table("oa_questions").select("*")
                             .in_("section_id", list(sec_pos)).execute().data or [])
                 if q["qtype"] == "coding" and q.get("problem_id")] if sec_pos else []
    qids = [q["id"] for q in questions]
    starters = {p["id"]: (p.get("starter_code") or {}) for p in (
        db_client.table("oa_problems").select("id, starter_code").in_(
            "id", list({pid for q in questions for pid in ([q["problem_id"]] + list(q.get("problem_pool") or []))}))
        .execute().data or [])} if questions else {}

    best: Dict[tuple, dict] = {}
    for chunk in _chunks(list(attempts)):
        if not qids:
            break
        for sub in db_client.table("oa_submissions").select("attempt_id, question_id, language, source, score, created_at") \
                .in_("attempt_id", chunk).in_("question_id", qids).execute().data or []:
            k = (sub["attempt_id"], sub["question_id"])
            cur = best.get(k)
            if not cur or (float(sub["score"]), str(sub["created_at"])) > (float(cur["score"]), str(cur["created_at"])):
                best[k] = sub
        for ans in db_client.table("oa_answers").select("attempt_id, question_id, language, answer") \
                .in_("attempt_id", chunk).in_("question_id", qids).execute().data or []:
            k = (ans["attempt_id"], ans["question_id"])
            if k not in best and ans.get("answer") and ans.get("language"):   # never submitted: use the saved draft
                best[k] = {"language": ans["language"], "source": ans["answer"], "score": -1, "created_at": "", "draft": True}

    apps = {a["id"]: a for a in list_applications_for_job(job_id)}
    people = get_profiles_basic([a["student_id"] for a in apps.values()])
    names = {app_id: _display_name(people.get(a["student_id"], {})) for app_id, a in apps.items()}
    return {"attempts": attempts, "questions": questions, "sec_pos": sec_pos, "starters": starters, "best": best, "names": names}


def _prepare_solutions(inputs: Dict[str, Any], question: dict) -> Dict[str, "oa_similarity.Solution"]:
    """Each solution is tagged with the problem that candidate was given; for a
    pooled question similarity() only compares candidates with the SAME problem."""
    out: Dict[str, oa_similarity.Solution] = {}
    for (attempt_id, qid), sub in inputs["best"].items():
        if qid != question["id"] or sub["language"] not in oa_similarity.LANGUAGES:
            continue
        attempt = inputs["attempts"][attempt_id]
        app_id = attempt["application_id"]
        problem_id = problem_for(attempt, question)
        starter = (inputs["starters"].get(problem_id) or {}).get(sub["language"], "")
        sol = oa_similarity.prepare(app_id, sub["language"], sub["source"], starter)
        sol.draft = bool(sub.get("draft"))
        sol.problem_id = problem_id
        out[app_id] = sol
    return out


@router.get(_BASE + "/similarity")
def similarity(
    job_id: str, drive_id: str,
    min_similarity: float = Query(default=oa_similarity.LEVEL_MEDIUM, ge=0.3, le=1.0),
    current_user: dict = Depends(require_company_role),
) -> Dict[str, Any]:
    """Pairs of candidates whose code for the same question looks copied, per question."""
    job, drive = _owned_drive(job_id, drive_id, current_user)
    assessment = _need_assessment(drive)
    inputs = _similarity_inputs(job_id, assessment)
    names = inputs["names"]
    report: List[Dict[str, Any]] = []
    involved: set = set()
    flagged_pairs = 0
    for q in sorted(inputs["questions"], key=lambda x: (inputs["sec_pos"].get(x["section_id"], 0), x["position"])):
        sols = _prepare_solutions(inputs, q)
        usable = [s for s in sols.values() if s.usable][:MAX_COMPARED_PER_QUESTION]
        by_problem: Dict[Optional[str], list] = {}
        for sol in usable:
            by_problem.setdefault(getattr(sol, "problem_id", None), []).append(sol)
        matches = [m for group in by_problem.values() for m in oa_similarity.compare_all(group, min_similarity)]
        matches.sort(key=lambda m: (-m.similarity, -m.raw_overlap, m.a, m.b))
        flagged_pairs += len(matches)
        for m in matches:
            involved.update((m.a, m.b))
        report.append({
            "question_id": q["id"], "title": q["title"], "section": inputs["sec_pos"].get(q["section_id"]),
            "position": q["position"], "compared": len(usable),
            "skipped": sum(1 for s in sols.values() if not s.usable),
            "pairs": [{
                "a": {"application_id": m.a, "name": names.get(m.a, "Candidate"), "draft": sols[m.a].draft},
                "b": {"application_id": m.b, "name": names.get(m.b, "Candidate"), "draft": sols[m.b].draft},
                "language": m.language, "similarity": m.similarity, "overlap": m.overlap,
                "raw_overlap": m.raw_overlap, "level": m.level,
            } for m in matches],
            "clusters": [{"size": len(g), "members": [{"application_id": x, "name": names.get(x, "Candidate")} for x in g]}
                         for g in oa_similarity.clusters(matches) if len(g) >= 3],
        })
    return {
        "note": SIMILARITY_NOTE, "min_similarity": min_similarity,
        "levels": {"high": oa_similarity.LEVEL_HIGH, "medium": oa_similarity.LEVEL_MEDIUM},
        "summary": {"flagged_pairs": flagged_pairs, "candidates_involved": len(involved)},
        "questions": report,
    }


@router.get(_BASE + "/similarity/compare")
def similarity_compare(
    job_id: str, drive_id: str,
    question_id: str = Query(...), a: str = Query(...), b: str = Query(...),
    current_user: dict = Depends(require_company_role),
) -> Dict[str, Any]:
    """Both candidates' code for one question side by side, with the shared lines marked."""
    job, drive = _owned_drive(job_id, drive_id, current_user)
    assessment = _need_assessment(drive)
    inputs = _similarity_inputs(job_id, assessment)
    question = next((q for q in inputs["questions"] if q["id"] == question_id), None)
    if not question:
        raise HTTPException(status_code=404, detail="Coding question not found in this assessment.")
    sols = _prepare_solutions(inputs, question)
    if a == b or a not in sols or b not in sols:
        raise HTTPException(status_code=404, detail="Both candidates need code for this question.")
    sa, sb = sols[a], sols[b]
    matches = oa_similarity.compare_all([x for x in (sa, sb) if x.usable], 0.0)
    match = matches[0] if matches else None
    lines_a, lines_b = oa_similarity.matched_lines(sa, sb) if sa.usable and sb.usable else ([], [])
    side = lambda s: {"application_id": s.key, "name": inputs["names"].get(s.key, "Candidate"), "language": s.language,
                      "source": s.source, "draft": s.draft, "matched_lines": lines_a if s is sa else lines_b,
                      "skipped": s.skipped}
    return {
        "note": SIMILARITY_NOTE, "question": {"id": question["id"], "title": question["title"]},
        "similarity": match.similarity if match else 0.0, "raw_overlap": match.raw_overlap if match else 0.0,
        "level": match.level if match else None, "comparable": sa.language == sb.language and sa.usable and sb.usable,
        "a": side(sa), "b": side(sb),
    }


# ── Webcam snapshots ────────────────────────────────────────────────

@router.get(_BASE + "/results/{application_id}/snapshots")
def result_snapshots(
    job_id: str, drive_id: str, application_id: str,
    current_user: dict = Depends(require_company_role),
) -> Dict[str, Any]:
    """The candidate's camera snapshots with short-lived signed URLs (they expire in minutes)."""
    job, drive = _owned_drive(job_id, drive_id, current_user)
    assessment = _need_assessment(drive)
    attempt = _first(db_client.table("oa_attempts").select("*").eq("application_id", application_id)
                     .eq("assessment_id", assessment["id"]).limit(1).execute())
    if not attempt:
        raise HTTPException(status_code=404, detail="No attempt found for that applicant.")
    rows = (
        db_client.table("oa_snapshots").select("id, question_id, path, taken_at, faces")
        .eq("attempt_id", attempt["id"]).order("taken_at", desc=False).limit(oa_snapshots.MAX_PER_ATTEMPT)
        .execute().data or []
    )
    urls = oa_snapshots.signed_urls([r["path"] for r in rows])
    sections = db_client.table("oa_sections").select("id, position").eq("assessment_id", assessment["id"]).execute().data or []
    sec_pos = {x["id"]: x["position"] for x in sections}
    qrows = db_client.table("oa_questions").select("id, section_id, position, title") \
        .in_("section_id", list(sec_pos)).execute().data or [] if sec_pos else []
    where = {q["id"]: {"section": sec_pos.get(q["section_id"]), "position": q["position"], "title": q["title"]} for q in qrows}
    started = _parse_ts(attempt["started_at"])
    return {
        "mode": attempt.get("webcam_mode") or "off",
        "consented_at": str(attempt["webcam_consent_at"]) if attempt.get("webcam_consent_at") else None,
        "retention_days": oa_snapshots.retention_days(),
        "items": [{
            "id": r["id"], "taken_at": str(r["taken_at"]), "faces": r.get("faces"),
            "offset_seconds": max(0, int((_parse_ts(r["taken_at"]) - started).total_seconds())),
            "question": where.get(r.get("question_id")), "url": urls.get(r["path"]),
        } for r in rows],
    }
