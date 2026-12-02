"""Company-authored OA coding problems — /company/oa/problems

  POST   /company/oa/problems              create a problem and validate it (draft -> validated | rejected)
  PUT    /company/oa/problems/{id}         replace it and re-validate (refused once a started assessment uses it)
  POST   /company/oa/problems/{id}/clone   copy a platform or own problem into a private, editable draft
  DELETE /company/oa/problems/{id}         delete it, or archive it when an assessment uses it

Listing and previewing stay in routers/company/assessment.py (GET /company/oa/problems[/{id}]).

The company sends the statement, signature, reference solution(s) and test INPUTS
only. Expected outputs are produced on the server by running the reference
solution in the sandboxed judge (services/candidate/oa_validate.py). Only the
owning company can touch a problem; any other id answers 404.
"""

from __future__ import annotations

import logging
import re
import secrets
from datetime import datetime, timezone
from typing import Any, Dict, List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, field_validator, model_validator

from ...deps import db_client, require_company_role
from ...services import llm_quota
from ...services.candidate import oa_judge, oa_validate
from ..candidate.assessment import _first
from .assessment import _company, can_see_problem, owner_view

log = logging.getLogger(__name__)
router = APIRouter(prefix="/company/oa/problems", tags=["company-oa-problems"])

_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,39}$")
# Words that would break a generated Python / JavaScript / Java / C++ starter.
_RESERVED = frozenset("""
abstract and as assert async auto await bool boolean break byte case catch char class const constexpr continue
def default del delete do double elif else enum except explicit export extends extern false final finally float
for friend from function global goto if implements import in inline instanceof int interface is lambda let long
mutable namespace native new none nonlocal not null operator or package pass private protected public raise
register return short signed sizeof static string struct super switch synchronized template this throw throws
transient true try typedef typename typeof union unsigned using var virtual void volatile while with yield
""".split())


def _check_identifier(name: str, what: str) -> str:
    if not _IDENT.match(name or ""):
        raise ValueError(f"{what} must start with a letter or _ and use only letters, digits and _ (max 40).")
    if name.lower() in _RESERVED or oa_judge.snake_case(name) in _RESERVED:
        raise ValueError(f"{what} '{name}' is a reserved word in one of the supported languages.")
    return name


# ── Schemas ─────────────────────────────────────────────────────────

class TestCaseIn(BaseModel):
    args: List[Any] = Field(max_length=16)
    is_visible: bool = False
    weight: Optional[float] = Field(default=None, ge=0, le=100)

    @field_validator("args")
    @classmethod
    def _json(cls, v: List[Any]) -> List[Any]:
        if not oa_validate.finite_json(v):
            raise ValueError("Test inputs must be plain JSON (no NaN / Infinity).")
        return v


class ProblemIn(BaseModel):
    title: str = Field(min_length=3, max_length=120)
    difficulty: Optional[Literal["Easy", "Medium", "Hard"]] = None
    topics: List[str] = Field(default_factory=list, max_length=8)
    statement_html: str = Field(min_length=1, max_length=20_000)
    constraints_html: str = Field(default="", max_length=5_000)
    function_name: str
    params: List[str] = Field(default_factory=list, max_length=8)
    compare: Literal["exact", "unordered"] = "exact"
    time_limit_ms: Optional[int] = Field(default=None, ge=100, le=5000)
    # The database allows 32 MB; the API keeps a floor that every runtime can start under.
    memory_mb: Optional[int] = Field(default=None, ge=128, le=1024)
    reference_solutions: Dict[str, str]
    tests: List[TestCaseIn] = Field(min_length=1, max_length=oa_validate.MAX_TESTS)

    @field_validator("function_name")
    @classmethod
    def _fn(cls, v: str) -> str:
        return _check_identifier(v, "The function name")

    @field_validator("params")
    @classmethod
    def _params(cls, v: List[str]) -> List[str]:
        for p in v:
            _check_identifier(p, "A parameter name")
        if len({oa_judge.snake_case(p) for p in v}) != len(v):
            raise ValueError("Parameter names must be distinct.")
        return v

    @field_validator("topics")
    @classmethod
    def _topics(cls, v: List[str]) -> List[str]:
        return [t.strip()[:60] for t in v if t.strip()]

    @model_validator(mode="after")
    def _solutions(self) -> "ProblemIn":
        unknown = set(self.reference_solutions) - set(oa_validate.REFERENCE_LANGUAGES)
        if unknown:
            raise ValueError(f"Unsupported reference language(s): {', '.join(sorted(unknown))}.")
        if not (self.reference_solutions.get("python") or "").strip():
            raise ValueError("A Python reference solution is required.")
        if any(len(src) > oa_judge.MAX_SOURCE_CHARS for src in self.reference_solutions.values()):
            raise ValueError(f"A reference solution is longer than {oa_judge.MAX_SOURCE_CHARS} characters.")
        return self


# ── Helpers ─────────────────────────────────────────────────────────

def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _new_id(title: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:40].strip("-") or "problem"
    return f"co-{slug}-{secrets.token_hex(3)}"


def _owned(problem_id: str, company_id: str) -> dict:
    p = _first(db_client.table("oa_problems").select("*").eq("id", problem_id).limit(1).execute())
    if not p or p.get("company_id") != company_id:
        raise HTTPException(status_code=404, detail="Problem not found.")
    return p


def _usage(problem_id: str) -> Dict[str, Any]:
    """Assessments whose questions use this problem (directly or in a pool), and
    whether any of them has been started (= locked)."""
    q1 = db_client.table("oa_questions").select("section_id").eq("problem_id", problem_id).execute().data or []
    q2 = db_client.table("oa_questions").select("section_id").contains("problem_pool", [problem_id]).execute().data or []
    section_ids = list({q["section_id"] for q in q1 + q2})
    if not section_ids:
        return {"assessment_ids": [], "locked": False}
    sections = db_client.table("oa_sections").select("assessment_id").in_("id", section_ids).execute().data or []
    assessment_ids = list({s["assessment_id"] for s in sections})
    attempts = db_client.table("oa_attempts").select("id").in_("assessment_id", assessment_ids).limit(1).execute().data \
        if assessment_ids else []
    return {"assessment_ids": assessment_ids, "locked": bool(attempts)}


def _validate(body: ProblemIn, company_id: str) -> oa_validate.ValidationResult:
    """Run the sandboxed validation, counting it against the company's daily limit."""
    try:
        oa_validate.require_production_judge()          # before charging: nothing would run
    except oa_validate.ValidatorUnavailable as e:
        raise HTTPException(status_code=503, detail=str(e))
    llm_quota.charge_llm_call(company_id, llm_quota.OA_VALIDATE)
    try:
        return oa_validate.validate_problem(
            body.model_dump(include={"title", "statement_html", "constraints_html", "function_name", "params",
                                     "compare", "time_limit_ms", "memory_mb"}),
            {k: v for k, v in body.reference_solutions.items() if v.strip()},
            [t.model_dump() for t in body.tests],
        )
    except oa_validate.ValidatorUnavailable as e:
        log.warning("OA problem validation unavailable: %s", e)
        raise HTTPException(status_code=503, detail=str(e))


def _row(body: ProblemIn, result: oa_validate.ValidationResult) -> Dict[str, Any]:
    return {
        "title": body.title.strip(), "difficulty": body.difficulty, "topics": body.topics,
        "statement_html": result.statement_html, "constraints_html": result.constraints_html,
        "function_name": body.function_name, "params": body.params,
        "starter_code": {},                      # generated per language from the signature (oa_judge.starter_for)
        "languages": result.languages, "signature": result.signature, "compare": body.compare,
        "time_limit_ms": body.time_limit_ms, "memory_mb": body.memory_mb,
        "status": result.status, "validated": result.validated,
        "validation_report": result.report, "updated_at": _now(),
    }


def _replace_children(problem_id: str, body: ProblemIn, result: oa_validate.ValidationResult) -> None:
    """Tests (only when every expected value is known) and reference solutions."""
    db_client.table("oa_problem_tests").delete().eq("problem_id", problem_id).execute()
    if result.tests:
        db_client.table("oa_problem_tests").insert([
            {"problem_id": problem_id, "position": i, "args": t["args"], "expected": t["expected"],
             "is_visible": t["is_visible"], "weight": t["weight"]}
            for i, t in enumerate(result.tests, start=1)
        ]).execute()
    db_client.table("oa_problem_solutions").delete().eq("problem_id", problem_id).execute()
    sols = [{"problem_id": problem_id, "language": lang, "source": src}
            for lang, src in body.reference_solutions.items() if src.strip()]
    if sols:
        db_client.table("oa_problem_solutions").insert(sols).execute()


def _response(problem_id: str) -> Dict[str, Any]:
    p = _first(db_client.table("oa_problems").select("*").eq("id", problem_id).limit(1).execute())
    return owner_view(p)


# ── Routes ──────────────────────────────────────────────────────────

@router.post("", status_code=201)
def create_problem(body: ProblemIn, current_user: dict = Depends(require_company_role)) -> Dict[str, Any]:
    company = _company(current_user)
    result = _validate(body, company["id"])
    problem_id = _new_id(body.title)
    db_client.table("oa_problems").insert({
        "id": problem_id, **_row(body, result), "company_id": company["id"], "visibility": "private",
        "active": True, "created_by": current_user["id"], "cloned_from": None,
    }).execute()
    _replace_children(problem_id, body, result)
    return _response(problem_id)


@router.put("/{problem_id}")
def update_problem(problem_id: str, body: ProblemIn, current_user: dict = Depends(require_company_role)) -> Dict[str, Any]:
    company = _company(current_user)
    _owned(problem_id, company["id"])
    usage = _usage(problem_id)
    if usage["locked"]:
        raise HTTPException(
            status_code=409,
            detail="Candidates have already started an assessment that uses this problem, so it can no longer "
                   "be changed. Clone it to make a new version.",
        )
    result = _validate(body, company["id"])
    if not result.validated and usage["assessment_ids"]:
        # Saving would leave an assessment pointing at a broken problem: keep the old version.
        raise HTTPException(status_code=422, detail={
            "message": "This problem is used in an assessment, so a version that fails validation isn't saved. "
                       "The previous version is unchanged.",
            "validation_report": result.report,
        })
    db_client.table("oa_problems").update(_row(body, result)).eq("id", problem_id).eq("company_id", company["id"]).execute()
    _replace_children(problem_id, body, result)
    return _response(problem_id)


@router.post("/{problem_id}/clone", status_code=201)
def clone_problem(problem_id: str, current_user: dict = Depends(require_company_role)) -> Dict[str, Any]:
    """A private, editable draft copy. It must be validated (PUT, with a reference
    solution) before it can be used: a platform problem's answer key is not copied."""
    company = _company(current_user)
    src = _first(db_client.table("oa_problems").select("*").eq("id", problem_id).limit(1).execute())
    if not can_see_problem(src, company["id"]) or (src.get("company_id") is None and not src.get("active")):
        raise HTTPException(status_code=404, detail="Problem not found.")
    own = src.get("company_id") == company["id"]
    new_id = _new_id(src["title"])
    db_client.table("oa_problems").insert({
        "id": new_id, "title": (src["title"] + " (copy)")[:120], "difficulty": src.get("difficulty"),
        "topics": src.get("topics") or [], "statement_html": src["statement_html"],
        "constraints_html": src.get("constraints_html") or "", "function_name": src["function_name"],
        "params": src.get("params") or [], "starter_code": src.get("starter_code") or {},
        "languages": src.get("languages") or [], "signature": src.get("signature"),
        "compare": src.get("compare") or "exact", "time_limit_ms": src.get("time_limit_ms"),
        "memory_mb": src.get("memory_mb"), "company_id": company["id"], "visibility": "private",
        "status": "draft", "validated": False, "active": True,
        # An own problem's last report keeps its test inputs editable even when it had none stored.
        "validation_report": src.get("validation_report") if own else None,
        "cloned_from": src["id"], "created_by": current_user["id"], "updated_at": _now(),
    }).execute()
    tests = db_client.table("oa_problem_tests").select("position, args, expected, is_visible, weight") \
        .eq("problem_id", src["id"]).order("position", desc=False).execute().data or []
    if tests:
        db_client.table("oa_problem_tests").insert([
            {"problem_id": new_id, "position": t["position"], "args": t["args"], "expected": t["expected"],
             "is_visible": t["is_visible"],
             "weight": t.get("weight") if t.get("weight") is not None else oa_validate.default_weight(t["is_visible"])}
            for t in tests
        ]).execute()
    if own:   # only a company's OWN answer key travels with the copy
        sols = db_client.table("oa_problem_solutions").select("language, source").eq("problem_id", src["id"]) \
            .execute().data or []
        if sols:
            db_client.table("oa_problem_solutions").insert(
                [{"problem_id": new_id, "language": s["language"], "source": s["source"]} for s in sols]).execute()
    return _response(new_id)


@router.delete("/{problem_id}")
def delete_problem(problem_id: str, current_user: dict = Depends(require_company_role)) -> Dict[str, Any]:
    """Delete an unused problem; archive (hide from the library, keep for the
    assessments that use it) one that an assessment references."""
    company = _company(current_user)
    _owned(problem_id, company["id"])
    if _usage(problem_id)["assessment_ids"]:
        db_client.table("oa_problems").update({"active": False, "updated_at": _now()}) \
            .eq("id", problem_id).eq("company_id", company["id"]).execute()
        return {"id": problem_id, "archived": True, "deleted": False}
    db_client.table("oa_problems").delete().eq("id", problem_id).eq("company_id", company["id"]).execute()
    return {"id": problem_id, "archived": False, "deleted": True}
