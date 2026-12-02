"""Server-side validation of company-authored OA coding problems.

The in-app version of scripts/oa_import/build_seed.py. A company submits the
problem, a reference solution (Python required, JavaScript / Java / C++
optional) and test INPUTS with a visible flag. It never types expected values:

  1. the Python reference runs on every input inside the sandboxed judge (cases
     without "expected" come back as status "ran"); each output becomes that
     case's expected value,
  2. a static signature is inferred from the inputs + outputs (Java / C++ are
     offered only when one can be),
  3. every other reference solution runs against those expected values (the
     problem's compare mode applies) and any disagreement is reported,
  4. a quality gate checks the test set.

The problem is 'validated' only when every run succeeded and every rule passed;
otherwise 'rejected', with a report listing everything that failed.

Company code is NEVER executed by the local judge: validation refuses to run
unless the judge backend is Piston (ValidatorUnavailable -> 503 in the API).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from . import oa_judge, oa_signature
from ...utils.html_sanitize import sanitize_html

# ── Quality gate ────────────────────────────────────────────────────
MIN_TESTS = 8
MAX_TESTS = 50
MIN_VISIBLE, MAX_VISIBLE = 2, 3
MIN_HIDDEN = 3
MAX_CASE_INPUT_BYTES = 64 * 1024
MAX_TOTAL_INPUT_BYTES = 1024 * 1024
MAX_OUTPUT_BYTES = 64 * 1024

REFERENCE_LANGUAGES = ("python", "javascript", "java", "cpp")


class ValidatorUnavailable(Exception):
    """The sandboxed judge is not configured / reachable / free. Nothing was judged."""


@dataclass
class ValidationResult:
    status: str                                   # validated | rejected
    statement_html: str
    constraints_html: str
    tests: List[Dict[str, Any]]                   # {args, expected, is_visible, weight}; [] if outputs are unknown
    signature: Optional[Dict[str, Any]]
    languages: List[str]
    report: Dict[str, Any] = field(default_factory=dict)

    @property
    def validated(self) -> bool:
        return self.status == "validated"


def require_production_judge() -> None:
    """Fail closed: company code only ever runs in the Piston sandbox."""
    if oa_judge.backend() != "piston" or not oa_judge.judge_enabled():
        raise ValidatorUnavailable(
            "Problem validation needs the sandboxed code runner (OA_JUDGE_BACKEND=piston with "
            "OA_PISTON_URL). Company code is never run on the API server itself."
        )


def _key(args: Any) -> str:
    return json.dumps(args, sort_keys=True, separators=(",", ":"))


def default_weight(is_visible: bool) -> float:
    return 0.0 if is_visible else 1.0


def _rule(rules: List[dict], rule: str, ok: bool, message: str) -> None:
    rules.append({"rule": rule, "ok": bool(ok), "message": message})


def _quality_rules(params: List[str], cases: List[Dict[str, Any]]) -> List[dict]:
    rules: List[dict] = []
    n = len(cases)
    visible = [c for c in cases if c["is_visible"]]
    hidden = [c for c in cases if not c["is_visible"]]
    keys = [_key(c["args"]) for c in cases]

    _rule(rules, "min_tests", n >= MIN_TESTS, f"At least {MIN_TESTS} test cases (you have {n}).")
    _rule(rules, "max_tests", n <= MAX_TESTS, f"At most {MAX_TESTS} test cases (you have {n}).")
    _rule(rules, "visible_count", MIN_VISIBLE <= len(visible) <= MAX_VISIBLE,
          f"{MIN_VISIBLE} to {MAX_VISIBLE} visible examples (you have {len(visible)}).")
    _rule(rules, "hidden_count", len(hidden) >= MIN_HIDDEN,
          f"At least {MIN_HIDDEN} hidden test cases (you have {len(hidden)}).")

    dupes = sorted({i + 1 for i, k in enumerate(keys) if keys.count(k) > 1})
    _rule(rules, "no_duplicates", not dupes,
          "No two test cases have the same input" + (f" (cases {', '.join(map(str, dupes))} repeat)." if dupes else "."))

    visible_keys = {_key(c["args"]) for c in visible}
    beyond = [c for c in hidden if _key(c["args"]) not in visible_keys]
    _rule(rules, "hidden_beyond_examples", bool(beyond),
          "At least one hidden test case is not just a copy of a visible example.")

    hidden_weight = sum(float(c["weight"]) for c in hidden)
    _rule(rules, "hidden_weight", hidden_weight > 0,
          "Hidden test cases carry some weight (otherwise the problem can't award points).")

    bad_arity = [i + 1 for i, c in enumerate(cases)
                 if not isinstance(c["args"], list) or len(c["args"]) != len(params)]
    _rule(rules, "arity", not bad_arity,
          f"Every test case gives exactly {len(params)} argument(s): {', '.join(params) or '(none)'}"
          + (f" (cases {', '.join(map(str, bad_arity))} don't)." if bad_arity else "."))

    sizes = [len(_key(c["args"]).encode()) for c in cases]
    big = [i + 1 for i, s in enumerate(sizes) if s > MAX_CASE_INPUT_BYTES]
    _rule(rules, "input_size", not big and sum(sizes) <= MAX_TOTAL_INPUT_BYTES,
          f"Each input is at most {MAX_CASE_INPUT_BYTES // 1024} KB and all together at most "
          f"{MAX_TOTAL_INPUT_BYTES // (1024 * 1024)} MB" + (f" (cases {', '.join(map(str, big))} are too big)." if big else "."))
    return rules


def _bad_output(value: Any) -> Optional[str]:
    """Why a reference output can't be stored as an expected value (None = fine)."""
    try:
        text = json.dumps(value, allow_nan=False)
    except (TypeError, ValueError):
        return "returned a value that isn't plain JSON (NaN / Infinity or an unsupported type)"
    if len(text.encode()) > MAX_OUTPUT_BYTES:
        return f"returned more than {MAX_OUTPUT_BYTES // 1024} KB"
    return None


def _judge(language: str, source: str, function_name: str, cases: List[dict], compare: str,
           signature: Optional[dict], limits: oa_judge.Limits) -> oa_judge.JudgeRun:
    require_production_judge()
    try:
        return oa_judge.judge(language, source, function_name, cases, compare, signature, limits)
    except oa_judge.JudgeBusy as e:
        raise ValidatorUnavailable("The code runner is busy. Try validating again in a minute.") from e
    except oa_judge.JudgeUnavailable as e:
        raise ValidatorUnavailable(f"The code runner is unavailable: {e}") from e


def _run_failure(language: str, run: oa_judge.JudgeRun, n_cases: int, limits: oa_judge.Limits) -> List[str]:
    """Everything wrong with one reference run that isn't about the outputs' values."""
    label = {"python": "Python", "javascript": "JavaScript", "java": "Java", "cpp": "C++"}[language]
    if run.compile_error:
        return [f"{label} reference doesn't compile: {run.compile_error}"]
    if run.crash:
        kind = "timed out" if run.crash_kind == "time_limit" else "crashed"
        return [f"{label} reference {kind} before finishing: {run.crash}"]
    errors = []
    for o in run.outcomes:
        if o.status == "timeout":
            errors.append(f"{label} reference timed out on case {o.index + 1} (limit {limits.case_ms()} ms).")
        elif o.status == "error":
            msg = o.error or "error"
            if "JSON serializable" in msg:
                msg += " — outputs must be plain JSON: numbers, strings, booleans, null, lists, objects"
            errors.append(f"{label} reference failed on case {o.index + 1}: {msg}")
    if len(run.outcomes) < n_cases:
        errors.append(f"{label} reference reported {len(run.outcomes)} of {n_cases} results.")
    return errors


def validate_problem(
    problem: Dict[str, Any],
    reference_solutions: Dict[str, str],
    test_inputs: List[Dict[str, Any]],
) -> ValidationResult:
    """Validate one problem. `problem` carries title, statement_html, constraints_html,
    function_name, params, compare, time_limit_ms, memory_mb. `test_inputs` are
    {args, is_visible, weight?}. Raises ValidatorUnavailable when the sandbox
    can't be used; every other problem is reported, never raised."""
    require_production_judge()
    params: List[str] = list(problem.get("params") or [])
    fn = problem["function_name"]
    compare = problem.get("compare") or "exact"
    limits = oa_judge.limits_for(problem)
    cases = [
        {"args": t["args"], "is_visible": bool(t.get("is_visible")),
         "weight": float(t["weight"]) if t.get("weight") is not None else default_weight(bool(t.get("is_visible")))}
        for t in test_inputs
    ]
    statement = sanitize_html(problem.get("statement_html") or "")
    constraints = sanitize_html(problem.get("constraints_html") or "")

    rules = _quality_rules(params, cases)
    errors: List[str] = []
    notes: List[str] = []
    runs: Dict[str, Dict[str, Any]] = {}
    case_report = [{"position": i + 1, "args": c["args"], "is_visible": c["is_visible"], "weight": c["weight"]}
                   for i, c in enumerate(cases)]
    if not statement.strip():
        errors.append("The statement is empty after removing unsupported HTML.")
    unknown = sorted(set(reference_solutions) - set(REFERENCE_LANGUAGES))
    if unknown:
        errors.append(f"Unsupported reference language(s): {', '.join(unknown)}.")
    if not (reference_solutions.get("python") or "").strip():
        errors.append("A Python reference solution is required.")

    structural = {"arity", "max_tests", "input_size"}
    runnable = not errors and all(r["ok"] for r in rules if r["rule"] in structural)
    expected: Optional[List[Any]] = None
    signature: Optional[Dict[str, Any]] = None

    if runnable:
        # 1. Python reference: produces the expected values.
        run = _judge("python", reference_solutions["python"], fn, [{"args": c["args"]} for c in cases],
                     compare, None, limits)
        failure = _run_failure("python", run, len(cases), limits)
        outputs: List[Any] = []
        for o in run.outcomes:
            if o.status == "ran":
                bad = _bad_output(o.actual)
                if bad:
                    failure.append(f"Python reference {bad} on case {o.index + 1}.")
                case_report[o.index]["output"] = o.actual
            elif o.error:
                case_report[o.index]["error"] = o.error
            outputs.append(o.actual)
        runs["python"] = {"ok": not failure, "verdict": oa_judge.overall_verdict(run) if not failure else "failed"}
        errors += failure
        if not failure:
            expected = outputs
            if all(v is None for v in outputs):
                _rule(rules, "outputs_not_all_null", False,
                      "The reference returns null for every case — is a return statement missing?")
            else:
                _rule(rules, "outputs_not_all_null", True, "The reference returns real values.")

    if expected is not None:
        # 2. Static types for Java / C++ (same as build_seed).
        try:
            signature = oa_signature.infer_signature(
                params, [{"args": c["args"], "expected": e} for c, e in zip(cases, expected)])
        except ValueError as e:
            notes.append(f"Java and C++ aren't offered for this problem: {e}")

        # 3. Every other reference must agree with Python, case by case.
        graded = [{"args": c["args"], "expected": e} for c, e in zip(cases, expected)]
        for lang in ("javascript", "java", "cpp"):
            src = (reference_solutions.get(lang) or "").strip()
            if not src:
                continue
            if lang in oa_judge.TYPED_LANGUAGES and signature is None:
                errors.append(f"The {lang} reference can't be checked: argument types couldn't be inferred "
                              "from the test data (see notes).")
                runs[lang] = {"ok": False, "verdict": "not_run"}
                continue
            run = _judge(lang, src, fn, graded, compare, signature, limits)
            failure = _run_failure(lang, run, len(cases), limits)
            disagreements = [
                {"case": o.index + 1, "python": expected[o.index], lang: o.actual}
                for o in run.outcomes if o.status == "fail"
            ]
            if disagreements:
                failure.append(f"The {lang} reference disagrees with the Python one on "
                               f"{len(disagreements)} case(s): "
                               + ", ".join(str(d["case"]) for d in disagreements[:10]) + ".")
            runs[lang] = {"ok": not failure, "verdict": oa_judge.overall_verdict(run),
                          "disagreements": disagreements[:20]}
            errors += failure

    ok = not errors and all(r["ok"] for r in rules)
    languages = ["javascript", "python"] + (["java", "cpp"] if signature else [])
    tests = (
        [{"args": c["args"], "expected": e, "is_visible": c["is_visible"], "weight": c["weight"]}
         for c, e in zip(cases, expected)]
        if expected is not None else []
    )
    report = {
        "ok": ok,
        "status": "validated" if ok else "rejected",
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "rules": rules,
        "errors": errors,
        "notes": notes,
        "runs": runs,
        "languages": languages,
        "limits": {"time_limit_ms": limits.case_ms(), "memory_mb": problem.get("memory_mb")},
        "cases": case_report,
    }
    return ValidationResult(
        status="validated" if ok else "rejected",
        statement_html=statement,
        constraints_html=constraints,
        tests=tests,
        signature=signature,
        languages=languages,
        report=report,
    )


def finite_json(value: Any) -> bool:
    """True when `value` round-trips as strict JSON (used for incoming test inputs)."""
    try:
        json.dumps(value, allow_nan=False)
        return True
    except (TypeError, ValueError):
        return False

