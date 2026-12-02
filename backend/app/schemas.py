from pydantic import BaseModel, Field, field_validator, model_validator
from typing import Optional, List, Union, Dict, Any
from datetime import date
from datetime import date as _date  # alias for use in `Optional[...] = None` fields literally named `date`
from uuid import UUID

from .utils.email_rules import is_valid_email_format


# ── Auth request payloads ──────────────────────────────────────────────
class AuthIn(BaseModel):
    email: str
    password: str
    role: str = "candidate"

    @field_validator("email")
    @classmethod
    def _validate_email_format(cls, v: str) -> str:
        if not is_valid_email_format(v):
            raise ValueError("Enter a valid email address.")
        return v


class SignupIn(AuthIn):
    """Accepts both camelCase and snake_case for firstName/lastName
    because the frontend sends snake_case on signup but camelCase elsewhere."""
    name: Optional[str] = None
    firstName: Optional[str] = Field(None, alias="firstName")
    lastName: Optional[str] = Field(None, alias="lastName")
    # Also accept snake_case from frontend auth.ts  (first_name / last_name)
    first_name: Optional[str] = None
    last_name: Optional[str] = None

    model_config = {"populate_by_name": True}

    @property
    def resolved_first_name(self) -> Optional[str]:
        return self.firstName or self.first_name

    @property
    def resolved_last_name(self) -> Optional[str]:
        return self.lastName or self.last_name


# ── User / Session response models ────────────────────────────────────
class UserOut(BaseModel):
    id: str
    email: str
    role: str = "candidate"
    # Which portal this account belongs in, decided here from the profiles row:
    # 'super_admin' for a Super Admin, otherwise the role. Tells the login page
    # where to go; it grants nothing (see require_admin_role / GET /admin/me).
    portal: str = "candidate"
    name: Optional[str] = None
    firstName: Optional[str] = None
    lastName: Optional[str] = None
    onboarded: bool = False
    # Candidate onboarding fields (unused for company/college accounts)
    skills: List[str] = Field(default_factory=list)
    interestedRoles: List[str] = Field(default_factory=list)
    collegeName: Optional[str] = None
    graduationYear: Optional[int] = None
    domain: Optional[str] = None
    collegeId: Optional[str] = None
    # Academic identity — `branch` gates drive eligibility (eligible_branches).
    degree: Optional[str] = None
    branch: Optional[str] = None
    # Stable candidate identity (job_drives_migration.sql, 1.6). `gender`
    # is aggregate-only and never shown to companies.
    cgpa: Optional[float] = None
    nationality: Optional[str] = None
    needsSponsorship: Optional[bool] = None
    sponsorshipCountry: Optional[str] = None
    gender: Optional[str] = None
    preferredLocations: List[str] = Field(default_factory=list)
    willingToRelocate: Optional[bool] = None


class SessionOut(BaseModel):
    user: UserOut
    token: str
    refreshToken: str = ""
    expiresAt: str


class RefreshIn(BaseModel):
    refreshToken: str


class OAuthSessionIn(BaseModel):
    """Sent after the frontend completes a Supabase OAuth (Google) redirect —
    accessToken/refreshToken/expiresAt are already-valid Supabase tokens from
    that client-side flow, not re-derived here."""
    accessToken: str
    refreshToken: str = ""
    expiresAt: str = ""
    role: str = "candidate"


class SetPasswordIn(BaseModel):
    """One-time password set for accounts created via Google OAuth, which
    never have a password at all — Google never shares it, by design.
    The password policy is enforced by the route (auth._enforce_password_policy)."""
    password: str


# ── Misc payloads ─────────────────────────────────────────────────────
class ForgotIn(BaseModel):
    email: str


class VerifyOtpIn(BaseModel):
    email: str
    code: str


class ResetIn(BaseModel):
    """Final step of both "forgot password" and a new TPO/Admin's set-password
    email link. The password policy is enforced by the route
    (auth._enforce_password_policy), not just in the form."""
    token: str
    password: str


class ProfileUpdateIn(BaseModel):
    name: Optional[str] = None
    firstName: Optional[str] = None
    lastName: Optional[str] = None
    onboarded: Optional[bool] = None
    skills: Optional[List[str]] = None
    interestedRoles: Optional[List[str]] = None
    collegeName: Optional[str] = None
    graduationYear: Optional[int] = None
    domain: Optional[str] = None
    # `branch` gates on-campus drive eligibility (job_drives.eligible_branches);
    # `degree` is informational.
    degree: Optional[str] = None
    branch: Optional[str] = None
    # ── Stable candidate identity (job_drives_migration.sql, 1.6) ──
    # `gender` is aggregate-only (College Portal diversity analytics) — it
    # is NEVER an eligibility filter and NEVER surfaced per-candidate to a
    # company. Free text, with a "prefer not to say" option in the UI.
    cgpa: Optional[float] = Field(default=None, ge=0, le=10)
    nationality: Optional[str] = None
    needsSponsorship: Optional[bool] = None
    sponsorshipCountry: Optional[str] = None
    gender: Optional[str] = None
    preferredLocations: Optional[List[str]] = None
    willingToRelocate: Optional[bool] = None

    @field_validator("graduationYear")
    @classmethod
    def _validate_graduation_year(cls, v: Optional[int]) -> Optional[int]:
        return _validate_graduation_year(v)


# ── College Portal payloads ───────────────────────────────────────────

class DriveEligibilityIn(BaseModel):
    branch: Optional[Union[str, List[str]]] = None
    graduationYear: Optional[int] = None
    minimumScore: Optional[float] = None


COLLEGE_DRIVE_STATUSES = ("Active", "Draft", "Closed")


def _validate_college_drive_status(v: Optional[str]) -> Optional[str]:
    # The dashboard counts drives by these exact labels; anything else would
    # be stored but silently vanish from every count.
    if v is not None and v not in COLLEGE_DRIVE_STATUSES:
        raise ValueError(f"status must be one of {COLLEGE_DRIVE_STATUSES}.")
    return v


class DriveIn(BaseModel):
    companyName: str
    role: str
    eligibility: DriveEligibilityIn = Field(default_factory=DriveEligibilityIn)
    date: date
    status: str = "Active"

    @field_validator("status")
    @classmethod
    def _status(cls, v: str) -> str:
        return _validate_college_drive_status(v)


class DriveUpdateIn(BaseModel):
    companyName: Optional[str] = None
    role: Optional[str] = None
    eligibility: Optional[DriveEligibilityIn] = None
    # `Optional[date] = None` here breaks under Pydantic/CPython: the class body
    # assigns the default (None) to the attribute named `date` BEFORE evaluating
    # the annotation, so `Optional[date]` sees the just-assigned None instead of
    # datetime.date and silently collapses to a None-only field. Verified via a
    # minimal repro; the `_date` alias sidesteps the name collision.
    date: Optional[_date] = None
    status: Optional[str] = None

    @field_validator("status")
    @classmethod
    def _status(cls, v: Optional[str]) -> Optional[str]:
        return _validate_college_drive_status(v)


_VALID_PLACEMENT_STATUSES = {"not_placed", "placed", "offer_declined"}

# Generous bounds so we reject obvious data-entry mistakes (typos, negative
# years) without rejecting real cohorts — not a strict academic-calendar rule.
_MIN_GRADUATION_YEAR = 1950


def _validate_graduation_year(v: Optional[int]) -> Optional[int]:
    if v is None:
        return v
    max_year = date.today().year + 10
    if v < _MIN_GRADUATION_YEAR or v > max_year:
        raise ValueError(f"graduationYear must be between {_MIN_GRADUATION_YEAR} and {max_year}")
    return v


class StudentIn(BaseModel):
    name: str
    email: str
    branch: str
    graduationYear: int

    @field_validator("email")
    @classmethod
    def _validate_email_format(cls, v: str) -> str:
        if not is_valid_email_format(v):
            raise ValueError("Enter a valid email address.")
        return v

    @field_validator("graduationYear")
    @classmethod
    def _validate_graduation_year_required(cls, v: int) -> int:
        return _validate_graduation_year(v)


class StudentUpdateIn(BaseModel):
    name: Optional[str] = None
    email: Optional[str] = None
    branch: Optional[str] = None
    graduationYear: Optional[int] = None
    placementStatus: Optional[str] = None

    @field_validator("email")
    @classmethod
    def _validate_email_format(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and not is_valid_email_format(v):
            raise ValueError("Enter a valid email address.")
        return v

    @field_validator("graduationYear")
    @classmethod
    def _validate_graduation_year_optional(cls, v: Optional[int]) -> Optional[int]:
        return _validate_graduation_year(v)

    @field_validator("placementStatus")
    @classmethod
    def _validate_placement_status(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and v not in _VALID_PLACEMENT_STATUSES:
            raise ValueError(f"placementStatus must be one of {sorted(_VALID_PLACEMENT_STATUSES)}")
        return v


class StudentBulkPlacementIn(BaseModel):
    studentIds: List[str]
    placementStatus: str

    @field_validator("studentIds")
    @classmethod
    def _validate_student_ids(cls, v: List[str]) -> List[str]:
        if not v:
            raise ValueError("studentIds must contain at least one id")
        return v

    @field_validator("placementStatus")
    @classmethod
    def _validate_bulk_placement_status(cls, v: str) -> str:
        if v not in _VALID_PLACEMENT_STATUSES:
            raise ValueError(f"placementStatus must be one of {sorted(_VALID_PLACEMENT_STATUSES)}")
        return v


# ── Student access control (student_access_and_onboarding_migration.sql) ──

_STUDENT_BLOCK_DURATIONS = ("1h", "24h", "7d", "30d", "custom")


class StudentBlockIn(BaseModel):
    """TPO temporarily blocks a student. Permanent restriction is a separate
    action (StudentRestrictIn) — see /{student_id}/restrict."""
    duration: str
    until: Optional[str] = Field(default=None, description="ISO instant; required when duration='custom'.")
    reason: str = Field(min_length=1, max_length=500)

    @field_validator("duration")
    @classmethod
    def _validate_duration(cls, v: str) -> str:
        if v not in _STUDENT_BLOCK_DURATIONS:
            raise ValueError(f"duration must be one of {_STUDENT_BLOCK_DURATIONS}.")
        return v

    @model_validator(mode="after")
    def _until_required_for_custom(self) -> "StudentBlockIn":
        if self.duration == "custom" and not self.until:
            raise ValueError("Provide 'until' for a custom duration.")
        return self


class StudentRestrictIn(BaseModel):
    reason: str = Field(min_length=1, max_length=500)


class StudentUnblockIn(BaseModel):
    reason: Optional[str] = Field(default=None, max_length=500)


class StudentOnboardIn(BaseModel):
    """Trigger onboarding invites for this TPO's students. `studentIds` scopes
    it to a specific set (e.g. the rows just exported); omitted = every
    active, not-yet-invited, not-yet-registered student in the college."""
    studentIds: Optional[List[str]] = None


class ShortlistFilterIn(BaseModel):
    branch: Optional[str] = None
    graduationYear: Optional[int] = None
    minimumScore: Optional[float] = None
    verificationStatus: Optional[str] = None


class DepartmentIn(BaseModel):
    name: str
    code: Optional[str] = None
    hodName: Optional[str] = None


class DepartmentUpdateIn(BaseModel):
    name: Optional[str] = None
    code: Optional[str] = None
    hodName: Optional[str] = None


# ── Admin Portal payloads ─────────────────────────────────────────────

class CollegeProvisionIn(BaseModel):
    """Admin provisions a College account and links it to a college — either an
    existing one (`college_id`, e.g. picked from the directory) or one found /
    created by name. City / state / type fill in the directory row."""
    email: str
    first_name: str = Field(min_length=1, max_length=60)
    last_name: str = Field(min_length=1, max_length=60)
    college_id: Optional[UUID] = None
    college_name: Optional[str] = Field(default=None, max_length=120)
    city: Optional[str] = Field(default=None, max_length=80)
    state: Optional[str] = Field(default=None, max_length=80)
    type: Optional[str] = Field(default=None, max_length=40)

    @field_validator("email")
    @classmethod
    def _validate_email_format(cls, v: str) -> str:
        v = v.strip()  # admins paste addresses with stray whitespace
        if not is_valid_email_format(v):
            raise ValueError("Enter a valid email address.")
        return v

    @model_validator(mode="after")
    def _college_required(self) -> "CollegeProvisionIn":
        if not self.college_id and not (self.college_name or "").strip():
            raise ValueError("Provide a college_id or a college_name.")
        return self


_BLOCK_DURATIONS = ("1h", "24h", "7d", "30d", "custom")


class BlockUserIn(BaseModel):
    """Admin blocks a user account, temporarily or permanently."""
    permanent: bool = False
    duration: Optional[str] = Field(default=None, description=f"One of {_BLOCK_DURATIONS}; required unless permanent.")
    until: Optional[str] = Field(default=None, description="ISO instant; required when duration='custom'.")
    reason: str = Field(min_length=1, max_length=500)

    @field_validator("duration")
    @classmethod
    def _validate_duration(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and v not in _BLOCK_DURATIONS:
            raise ValueError(f"duration must be one of {_BLOCK_DURATIONS}.")
        return v

    @model_validator(mode="after")
    def _duration_required_unless_permanent(self) -> "BlockUserIn":
        if not self.permanent:
            if not self.duration:
                raise ValueError("Provide a duration, or set permanent=true.")
            if self.duration == "custom" and not self.until:
                raise ValueError("Provide 'until' for a custom duration.")
        return self


class UnblockUserIn(BaseModel):
    reason: Optional[str] = Field(default=None, max_length=500)


class CreateDelegatedAdminIn(BaseModel):
    """Super Admin creates a delegated Admin account — provisioned the same
    way as a College account (see services/admin/provisioning.py), just
    without a college link. Permissions are granted separately afterwards."""
    email: str
    first_name: str = Field(min_length=1, max_length=60)
    last_name: str = Field(min_length=1, max_length=60)

    @field_validator("email")
    @classmethod
    def _validate_email_format(cls, v: str) -> str:
        v = v.strip()
        if not is_valid_email_format(v):
            raise ValueError("Enter a valid email address.")
        return v


_SCOPE_TYPES = ("global", "college", "company")


class GrantPermissionIn(BaseModel):
    """Super Admin grants one permission to a delegated admin, optionally
    scoped to a single college/company and/or with an expiry. Whether the
    permission itself supports that scope, and whether the resource exists,
    is validated in services/admin/permissions.grant_permission — this
    schema only checks shape."""
    permission: str = Field(min_length=1, max_length=60)
    scope_type: str = "global"
    scope_id: Optional[UUID] = None
    expires_at: Optional[str] = Field(default=None, description="ISO 8601 instant; omit for no expiry.")

    @field_validator("scope_type")
    @classmethod
    def _validate_scope_type(cls, v: str) -> str:
        if v not in _SCOPE_TYPES:
            raise ValueError(f"scope_type must be one of {_SCOPE_TYPES}.")
        return v

    @model_validator(mode="after")
    def _scope_id_required_when_scoped(self) -> "GrantPermissionIn":
        if self.scope_type != "global" and not self.scope_id:
            raise ValueError("scope_id is required when scope_type is not 'global'.")
        return self


# ── Company Portal payloads ───────────────────────────────────────────

class CompanySignupIn(BaseModel):
    """Atomic HR account + company registration."""
    email: str
    password: str
    first_name: str
    last_name: str
    company_name: str
    industry: str
    size: str
    hiring_domains: List[str] = Field(default_factory=list)

    @field_validator("email")
    @classmethod
    def _validate_email_format(cls, v: str) -> str:
        if not is_valid_email_format(v):
            raise ValueError("Enter a valid email address.")
        return v


class CompanyOut(BaseModel):
    id: str
    owner_id: str
    name: str
    industry: str
    size: str
    hiring_domains: List[str] = Field(default_factory=list)
    website: Optional[str] = None
    logo_url: Optional[str] = None
    is_verified: bool = False
    created_at: str


class CompanyUpdateIn(BaseModel):
    name: Optional[str] = None
    industry: Optional[str] = None
    size: Optional[str] = None
    hiring_domains: Optional[List[str]] = None
    website: Optional[str] = None
    logo_url: Optional[str] = None


# ── Job role payloads ──────────────────────────────────────────────────

VALID_ROLE_STATUSES = ("draft", "published", "archived")


class RoleCreateIn(BaseModel):
    title: str
    description: str
    required_skills: List[str] = Field(default_factory=list)
    experience_level: str
    deadline: date
    minimum_employability_score: int = Field(default=0, ge=0, le=100)


class RoleUpdateIn(BaseModel):
    title: Optional[str] = None
    description: Optional[str] = None
    required_skills: Optional[List[str]] = None
    experience_level: Optional[str] = None
    deadline: Optional[date] = None
    minimum_employability_score: Optional[int] = Field(default=None, ge=0, le=100)


class RoleOut(BaseModel):
    id: str
    company_id: str
    title: str
    description: str
    required_skills: List[str] = Field(default_factory=list)
    experience_level: str
    deadline: str
    minimum_employability_score: int = 0
    status: str
    created_at: str
    updated_at: str


# ── Jobs / Job board / Applications / Job-scoped scoring ───────────────
#
# Distinct from the legacy `job_roles` feature above. See
# db/jobs_and_applications_migration.sql.

JOB_EXPERIENCE_LEVELS = ("fresher", "0-1", "1-3", "3-5", "5+")
JOB_STATUSES = ("draft", "live", "closed")
JOB_VISIBILITIES = ("all", "restricted")
JOB_EMPLOYMENT_TYPES = ("full-time", "intern", "contract")
JOB_INTERVIEW_DURATIONS = (30, 60, 90)
JOB_INTERVIEW_MODES = ("ai", "live", "both")
# Per-college job drives (job_drives_migration.sql).
DRIVE_STATUSES = ("draft", "live", "closed")
ROUND_TYPES = ("tech", "hr", "managerial", "other")
ROUND_MODES = ("ai", "live")
ROUND_RESULT_STATUSES = ("pending", "shortlisted", "rejected")
# Statuses a company may set manually from the ranked-candidates view.
COMPANY_SETTABLE_APPLICATION_STATUSES = (
    "applied", "shortlisted", "in_interview", "hired", "rejected",
)
SCORING_DIMENSIONS = ("resume", "github", "leetcode", "interview", "assessment")


class ScreeningQuestionIn(BaseModel):
    question_text: str = Field(min_length=1, max_length=500)
    required: bool = True
    position: int = 0


class ScreeningQuestionOut(BaseModel):
    id: str
    question_text: str
    required: bool = True
    position: int = 0


class JobWeightsIn(BaseModel):
    """The five weight sliders. Must sum to exactly 100 — validated here
    AND re-checked against the DB CHECK constraint on job_weights."""
    resume_weight: int = Field(ge=0, le=100)
    github_weight: int = Field(ge=0, le=100)
    leetcode_weight: int = Field(ge=0, le=100)
    interview_weight: int = Field(ge=0, le=100)
    assessment_weight: int = Field(ge=0, le=100)

    @model_validator(mode="after")
    def _sum_to_100(self) -> "JobWeightsIn":
        total = (
            self.resume_weight + self.github_weight + self.leetcode_weight
            + self.interview_weight + self.assessment_weight
        )
        if total != 100:
            raise ValueError(f"Weights must sum to exactly 100 (got {total}).")
        return self


class JobWeightsOut(BaseModel):
    resume_weight: int
    github_weight: int
    leetcode_weight: int
    interview_weight: int
    assessment_weight: int



def _check_money_ranges(model) -> None:
    """min must not exceed max for each pay band that has both ends."""
    for lo, hi in (("ctc_min", "ctc_max"), ("stipend_min", "stipend_max"), ("ppo_ctc_min", "ppo_ctc_max")):
        a, b = getattr(model, lo), getattr(model, hi)
        if a is not None and b is not None and a > b:
            raise ValueError(f"{lo} cannot be greater than {hi}.")


class JobCreateIn(BaseModel):
    title: str = Field(min_length=3, max_length=150)
    description: str = Field(min_length=20, max_length=8000)
    domain: str
    experience_level: str
    location: str = Field(min_length=1, max_length=120)
    openings_count: int = Field(ge=1, le=10000)
    deadline: date
    visibility: str = "all"
    # Skill names (resolved to skills.id in the router; a name not already in
    # the master table is added as a custom, non-predefined skill).
    skills: List[str] = Field(default_factory=list)
    # colleges.id values — required (non-empty) only when visibility='restricted'.
    visible_college_ids: List[str] = Field(default_factory=list)
    weights: JobWeightsIn
    # Optional screening questions (screening_questions_migration.sql) — no AI
    # on the company side; just persisted against the job.
    screening_questions: Optional[List[ScreeningQuestionIn]] = None
    # If true the job is created directly as 'live' (after full validation);
    # otherwise it starts as 'draft'.
    publish: bool = False

    # ── Eligibility & offer detail (jobs_eligibility_migration.sql) ──
    employment_type: str = "full-time"
    interview_duration_minutes: int = 30
    interview_mode: str = "ai"
    is_on_campus: bool = True
    # min_cgpa / eligible_branches / eligible_batch_years are really only
    # meaningful for a restricted (typically on-campus) posting — they are
    # NOT hard-blocked when set on an open job, just ignored by the student
    # board query. Left as free-form so a company can still record them.
    min_cgpa: Optional[float] = Field(default=None, ge=0, le=10)
    eligible_branches: Optional[List[str]] = None
    eligible_batch_years: Optional[List[int]] = None
    ctc_min: Optional[float] = Field(default=None, ge=0)
    ctc_max: Optional[float] = Field(default=None, ge=0)
    ctc_currency: Optional[str] = "INR"
    # ── Internship offer detail (only meaningful when employment_type=='intern') ──
    stipend_min: Optional[float] = Field(default=None, ge=0)
    stipend_max: Optional[float] = Field(default=None, ge=0)
    internship_duration_months: Optional[int] = Field(default=None, ge=1, le=24)
    ppo_ctc_min: Optional[float] = Field(default=None, ge=0)
    ppo_ctc_max: Optional[float] = Field(default=None, ge=0)
    # ── Perks / benefits (any job) — free-form list ──
    perks: Optional[List[str]] = None

    @field_validator("employment_type")
    @classmethod
    def _emp_type(cls, v: str) -> str:
        if v not in JOB_EMPLOYMENT_TYPES:
            raise ValueError(f"employment_type must be one of {JOB_EMPLOYMENT_TYPES}.")
        return v

    @field_validator("interview_duration_minutes")
    @classmethod
    def _int_dur(cls, v: int) -> int:
        if v not in JOB_INTERVIEW_DURATIONS:
            raise ValueError(f"interview_duration_minutes must be one of {JOB_INTERVIEW_DURATIONS}.")
        return v

    @field_validator("interview_mode")
    @classmethod
    def _int_mode(cls, v: str) -> str:
        if v not in JOB_INTERVIEW_MODES:
            raise ValueError(f"interview_mode must be one of {JOB_INTERVIEW_MODES}.")
        return v

    @field_validator("domain")
    @classmethod
    def _domain(cls, v: str) -> str:
        if v not in ("tech", "non-tech"):
            raise ValueError("domain must be 'tech' or 'non-tech'.")
        return v

    @field_validator("experience_level")
    @classmethod
    def _exp(cls, v: str) -> str:
        if v not in JOB_EXPERIENCE_LEVELS:
            raise ValueError(f"experience_level must be one of {JOB_EXPERIENCE_LEVELS}.")
        return v

    @field_validator("visibility")
    @classmethod
    def _vis(cls, v: str) -> str:
        if v not in JOB_VISIBILITIES:
            raise ValueError(f"visibility must be one of {JOB_VISIBILITIES}.")
        return v

    @model_validator(mode="after")
    def _restricted_needs_colleges(self) -> "JobCreateIn":
        if self.visibility == "restricted" and not self.visible_college_ids:
            raise ValueError("Restricted jobs must list at least one college.")
        if self.visibility == "all":
            self.visible_college_ids = []
        return self

    @model_validator(mode="after")
    def _pay_ranges(self) -> "JobCreateIn":
        _check_money_ranges(self)
        return self


class JobUpdateIn(BaseModel):
    title: Optional[str] = Field(default=None, min_length=3, max_length=150)
    description: Optional[str] = Field(default=None, min_length=20, max_length=8000)
    domain: Optional[str] = None
    experience_level: Optional[str] = None
    location: Optional[str] = Field(default=None, min_length=1, max_length=120)
    openings_count: Optional[int] = Field(default=None, ge=1, le=10000)
    deadline: Optional[date] = None
    visibility: Optional[str] = None
    skills: Optional[List[str]] = None
    visible_college_ids: Optional[List[str]] = None
    weights: Optional[JobWeightsIn] = None
    screening_questions: Optional[List[ScreeningQuestionIn]] = None

    # ── Eligibility & offer detail (all optional on update) ──
    employment_type: Optional[str] = None
    interview_duration_minutes: Optional[int] = None
    interview_mode: Optional[str] = None
    is_on_campus: Optional[bool] = None
    min_cgpa: Optional[float] = Field(default=None, ge=0, le=10)
    eligible_branches: Optional[List[str]] = None
    eligible_batch_years: Optional[List[int]] = None
    ctc_min: Optional[float] = Field(default=None, ge=0)
    ctc_max: Optional[float] = Field(default=None, ge=0)
    ctc_currency: Optional[str] = None
    stipend_min: Optional[float] = Field(default=None, ge=0)
    stipend_max: Optional[float] = Field(default=None, ge=0)
    internship_duration_months: Optional[int] = Field(default=None, ge=1, le=24)
    ppo_ctc_min: Optional[float] = Field(default=None, ge=0)
    ppo_ctc_max: Optional[float] = Field(default=None, ge=0)
    perks: Optional[List[str]] = None

    @field_validator("employment_type")
    @classmethod
    def _emp_type(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and v not in JOB_EMPLOYMENT_TYPES:
            raise ValueError(f"employment_type must be one of {JOB_EMPLOYMENT_TYPES}.")
        return v

    @field_validator("interview_duration_minutes")
    @classmethod
    def _int_dur(cls, v: Optional[int]) -> Optional[int]:
        if v is not None and v not in JOB_INTERVIEW_DURATIONS:
            raise ValueError(f"interview_duration_minutes must be one of {JOB_INTERVIEW_DURATIONS}.")
        return v

    @field_validator("interview_mode")
    @classmethod
    def _int_mode(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and v not in JOB_INTERVIEW_MODES:
            raise ValueError(f"interview_mode must be one of {JOB_INTERVIEW_MODES}.")
        return v

    @field_validator("domain")
    @classmethod
    def _domain(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and v not in ("tech", "non-tech"):
            raise ValueError("domain must be 'tech' or 'non-tech'.")
        return v

    @field_validator("experience_level")
    @classmethod
    def _exp(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and v not in JOB_EXPERIENCE_LEVELS:
            raise ValueError(f"experience_level must be one of {JOB_EXPERIENCE_LEVELS}.")
        return v

    @field_validator("visibility")
    @classmethod
    def _vis(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and v not in JOB_VISIBILITIES:
            raise ValueError(f"visibility must be one of {JOB_VISIBILITIES}.")
        return v

    @model_validator(mode="after")
    def _pay_ranges(self) -> "JobUpdateIn":
        _check_money_ranges(self)
        return self


class JobOut(BaseModel):
    """Full job as the owning company sees it (includes weights)."""
    id: str
    company_id: str
    title: str
    description: str
    domain: str
    experience_level: str
    location: str
    openings_count: int
    deadline: str
    visibility: str
    status: str
    skills: List[str] = Field(default_factory=list)
    visible_college_ids: List[str] = Field(default_factory=list)
    weights: Optional[JobWeightsOut] = None
    application_count: int = 0
    # ── Eligibility & offer detail (jobs_eligibility_migration.sql) ──
    employment_type: str = "full-time"
    interview_duration_minutes: int = 30
    interview_mode: str = "ai"
    is_on_campus: bool = True
    min_cgpa: Optional[float] = None
    eligible_branches: List[str] = Field(default_factory=list)
    eligible_batch_years: List[int] = Field(default_factory=list)
    ctc_min: Optional[float] = None
    ctc_max: Optional[float] = None
    ctc_currency: Optional[str] = "INR"
    stipend_min: Optional[float] = None
    stipend_max: Optional[float] = None
    internship_duration_months: Optional[int] = None
    ppo_ctc_min: Optional[float] = None
    ppo_ctc_max: Optional[float] = None
    perks: List[str] = Field(default_factory=list)
    screening_questions: List[ScreeningQuestionOut] = Field(default_factory=list)
    created_at: str
    updated_at: str


class JobBoardCardOut(BaseModel):
    """A job as it appears on the student job board (no weights).

    `deadline` is the student's own college drive's apply_deadline (falls
    back to jobs.deadline when there is somehow no drive). `eligible` is
    computed per student by crud.compute_eligibility against that drive.
    """
    id: str
    title: str
    company_name: str
    location: str
    domain: str
    experience_level: str
    deadline: str
    summary: str
    already_applied: bool = False
    # ── Offer detail + this student's drive (job_drives_migration.sql) ──
    employment_type: str = "full-time"
    ctc_min: Optional[float] = None
    ctc_max: Optional[float] = None
    ctc_currency: Optional[str] = "INR"
    is_on_campus: bool = True
    eligible: bool = True
    # True when the job has screening questions — the board card uses this to
    # decide whether "Apply" opens the ApplicationFormModal or fires directly.
    has_screening_questions: bool = False


class JobDriveRoundOut(BaseModel):
    id: str
    drive_id: str
    round_number: int
    round_type: str
    mode: str
    window_start: Optional[str] = None
    window_end: Optional[str] = None


class JobDetailOut(JobBoardCardOut):
    """Full JD detail page for a student (still no weights). Carries the
    student's own college's drive: apply deadline, OA window, full round
    list, and the eligibility verdict."""
    description: str
    required_skills: List[str] = Field(default_factory=list)
    openings_count: int
    application_status: Optional[str] = None
    # The student's own application id for this job (None until they apply) —
    # entry point for Prep Plan / Resume Tailoring.
    application_id: Optional[str] = None
    interview_mode: str = "ai"
    # Internship offer detail + perks.
    stipend_min: Optional[float] = None
    stipend_max: Optional[float] = None
    internship_duration_months: Optional[int] = None
    ppo_ctc_min: Optional[float] = None
    ppo_ctc_max: Optional[float] = None
    perks: List[str] = Field(default_factory=list)
    # This student's college drive (None only if no drive exists yet).
    drive_id: Optional[str] = None
    apply_deadline: Optional[str] = None
    oa_window_start: Optional[str] = None
    oa_window_end: Optional[str] = None
    rounds: List[JobDriveRoundOut] = Field(default_factory=list)
    ineligible_reason: Optional[str] = None
    screening_questions: List[ScreeningQuestionOut] = Field(default_factory=list)


class DraftJDIn(BaseModel):
    brief: str = Field(min_length=10, max_length=4000)
    title: Optional[str] = None
    domain: Optional[str] = None
    experience_level: Optional[str] = None
    location: Optional[str] = None
    skills: List[str] = Field(default_factory=list)


class DraftJDOut(BaseModel):
    description: str


class ApplicationRoundResultOut(BaseModel):
    """One application's status at one round of its drive."""
    id: str
    application_id: str
    round_id: str
    round_number: int
    round_type: str
    mode: str
    status: str
    round_score: Optional[float] = None
    decided_at: Optional[str] = None
    window_start: Optional[str] = None
    window_end: Optional[str] = None


class ApplicationOut(BaseModel):
    id: str
    student_id: str
    job_id: str
    company_id: str
    status: str
    applied_at: str
    updated_at: str
    # Denormalized display fields for the student's application tracker.
    job_title: Optional[str] = None
    company_name: Optional[str] = None
    placement_probability: Optional[float] = None
    # "Round X of Y" progress for the student's tracker. current_round is
    # the highest round they've been shortlisted into (1 = not yet through
    # round 1); total_rounds is the drive's round count.
    current_round: Optional[int] = None
    total_rounds: Optional[int] = None


class ApplicationDetailOut(ApplicationOut):
    """ApplicationOut plus the full per-round result list for this
    application, so the student can see which round they're on."""
    round_results: List[ApplicationRoundResultOut] = Field(default_factory=list)


# ── Screener questions + cover letter at apply (screening_questions_migration.sql) ──


class DraftedScreenerAnswerOut(BaseModel):
    question_id: str
    question_text: str
    required: bool = True
    answer: str = ""
    student_input_required: bool = False


class ApplicationDraftOut(BaseModel):
    """AI-drafted cover letter + per-question answers, returned when the
    ApplicationFormModal opens. Nothing is persisted here."""
    cover_letter: str = ""
    screening_answers: List[DraftedScreenerAnswerOut] = Field(default_factory=list)


class SubmittedScreenerAnswerIn(BaseModel):
    question_id: str
    answer: str = ""


class ApplyIn(BaseModel):
    """Optional body for POST /candidate/jobs/{job_id}/apply. Absent entirely
    when the job has no screening questions (the modal never opens)."""
    cover_letter: Optional[str] = None
    screening_answers: List[SubmittedScreenerAnswerIn] = Field(default_factory=list)


class ApplicationStatusUpdateIn(BaseModel):
    status: str

    @field_validator("status")
    @classmethod
    def _status(cls, v: str) -> str:
        if v not in COMPANY_SETTABLE_APPLICATION_STATUSES:
            raise ValueError(
                f"status must be one of {COMPANY_SETTABLE_APPLICATION_STATUSES}."
            )
        return v


class CompanyScreeningAnswerOut(BaseModel):
    question_text: str
    required: bool
    answer: Optional[str] = None


class ApplicationAnalysisOut(BaseModel):
    id: str
    application_id: str
    student_id: str
    job_id: str
    company_id: str
    analysis_json: Dict[str, Any]
    placement_probability: float
    weighted_composite: float
    weights_snapshot: Dict[str, Any]
    # Share of the job's weighting that had data when this was scored (0-100),
    # and the dimensions excluded for lack of data. None / [] on analyses
    # stored before db/job_scoring_coverage_migration.sql.
    weight_coverage_pct: Optional[float] = None
    unavailable_dimensions: List[str] = Field(default_factory=list)
    # Convenience copy of analysis_json["scoring_meta"] (coverage 0-1, and where the interview
    # number came from). Absent on analyses stored before it existed.
    scoring_meta: Optional[Dict[str, Any]] = None
    generated_at: str
    # What the student submitted at apply time — read back on the company's
    # applicant detail panel (and echoed to the student on their own view).
    cover_letter: Optional[str] = None
    screening_answers: List[CompanyScreeningAnswerOut] = Field(default_factory=list)


# ── Personalized preparation plan (prep_plan_migration.sql) ───────────


class PrepPriorityOut(BaseModel):
    title: str
    why: str


class PrepPhaseOut(BaseModel):
    name: str
    applies: bool
    timeframe: str
    action_items: List[str] = Field(default_factory=list)


class PrepPlanOut(BaseModel):
    application_id: str
    headline: str
    standing_summary: str
    priority_focus: PrepPriorityOut
    phases: List[PrepPhaseOut] = Field(default_factory=list)
    estimated_prep_time: str
    generated_at: str


# ── Resume tailoring (resume_tailoring_migration.sql) ─────────────────


class TailorHunkOut(BaseModel):
    id: str
    hunk_index: int
    section: Optional[str] = None
    original_bullet: str = ""
    rewritten_bullet: str = ""
    # [{op: 'equal'|'insert'|'delete', text}]
    word_diff: List[Dict[str, str]] = Field(default_factory=list)
    decision: str = "pending"


class TailorRunOut(BaseModel):
    run_id: str
    application_id: str
    original_text: str
    rewritten_text: Optional[str] = None
    final_text: Optional[str] = None
    pdf_ready: bool = False
    # Ordered reconstruction plan: [{kind:'keep', text} | {kind:'hunk', i}]
    segments: List[Dict[str, Any]] = Field(default_factory=list)
    hunks: List[TailorHunkOut] = Field(default_factory=list)
    generated_at: str


class TailorDecisionIn(BaseModel):
    hunk_id: str
    decision: str

    @field_validator("decision")
    @classmethod
    def _d(cls, v: str) -> str:
        if v not in ("accepted", "rejected"):
            raise ValueError("decision must be 'accepted' or 'rejected'.")
        return v


class TailorDecisionsIn(BaseModel):
    decisions: List[TailorDecisionIn] = Field(default_factory=list)


class TailorApplyOut(BaseModel):
    run_id: str
    final_text: str


class TailorPdfOut(BaseModel):
    url: str


class RankedApplicantOut(BaseModel):
    """One row of the company's ranked-candidates table for a job."""
    application_id: str
    student_id: str
    student_name: Optional[str] = None
    student_email: Optional[str] = None
    status: str
    applied_at: str
    placement_probability: Optional[float] = None
    weighted_composite: Optional[float] = None
    has_analysis: bool = False


# ── Job drives — per (job, college) instances (job_drives_migration.sql) ──



def _as_instant(value: Optional[str]):
    """Parse an ISO-8601 date/time to an aware datetime (naive = UTC), or None
    when it is not parseable. Windows must be compared as instants: as text,
    "10:00+05:30" sorts after "09:00+00:00" although it is five hours earlier."""
    if not value:
        return None
    from datetime import datetime, timezone
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _window_is_inverted(start: Optional[str], end: Optional[str]) -> bool:
    """True when both ends are set and `end` is not after `start`."""
    if not start or not end:
        return False
    a, b = _as_instant(start), _as_instant(end)
    if a is not None and b is not None:
        return b <= a
    return end <= start      # unparseable -> keep the old textual comparison


class JobDriveRoundIn(BaseModel):
    round_number: int = Field(ge=1)
    round_type: str
    mode: str
    window_start: Optional[str] = None
    window_end: Optional[str] = None

    @field_validator("round_type")
    @classmethod
    def _rt(cls, v: str) -> str:
        if v not in ROUND_TYPES:
            raise ValueError(f"round_type must be one of {ROUND_TYPES}.")
        return v

    @field_validator("mode")
    @classmethod
    def _rm(cls, v: str) -> str:
        if v not in ROUND_MODES:
            raise ValueError(f"mode must be one of {ROUND_MODES}.")
        return v

    @model_validator(mode="after")
    def _window_order(self) -> "JobDriveRoundIn":
        if _window_is_inverted(self.window_start, self.window_end):
            raise ValueError("A round's window_end must be after its window_start.")
        return self


class JobDriveIn(BaseModel):
    """Create/replace a drive for one college under a job. Rounds are
    optional here — they can be added later or applied from a template."""
    college_id: str
    is_on_campus: bool = True
    apply_deadline: str
    oa_window_start: Optional[str] = None
    oa_window_end: Optional[str] = None
    min_cgpa: Optional[float] = Field(default=None, ge=0, le=10)
    eligible_branches: Optional[List[str]] = None
    eligible_batch_years: Optional[List[int]] = None
    rounds: List[JobDriveRoundIn] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate(self) -> "JobDriveIn":
        if _window_is_inverted(self.oa_window_start, self.oa_window_end):
            raise ValueError("oa_window_end must be after oa_window_start.")
        nums = sorted(r.round_number for r in self.rounds)
        if nums and nums != list(range(1, len(nums) + 1)):
            raise ValueError("Round numbers must be a gap-free 1..N sequence.")
        return self


class JobDriveUpdateIn(BaseModel):
    is_on_campus: Optional[bool] = None
    apply_deadline: Optional[str] = None
    oa_window_start: Optional[str] = None
    oa_window_end: Optional[str] = None
    min_cgpa: Optional[float] = Field(default=None, ge=0, le=10)
    eligible_branches: Optional[List[str]] = None
    eligible_batch_years: Optional[List[int]] = None


class JobDriveOut(BaseModel):
    id: str
    job_id: str
    college_id: str
    college_name: Optional[str] = None
    status: str
    is_on_campus: bool
    apply_deadline: str
    oa_window_start: Optional[str] = None
    oa_window_end: Optional[str] = None
    min_cgpa: Optional[float] = None
    eligible_branches: List[str] = Field(default_factory=list)
    eligible_batch_years: List[int] = Field(default_factory=list)
    rounds: List[JobDriveRoundOut] = Field(default_factory=list)
    applicant_count: int = 0
    created_at: str
    updated_at: str


class DriveCloneIn(BaseModel):
    target_college_id: str
    apply_deadline: str
    oa_window_start: Optional[str] = None
    oa_window_end: Optional[str] = None
    # One {window_start, window_end} per source round, in round order.
    round_dates: List[Dict[str, Optional[str]]] = Field(default_factory=list)


class RoundDatesIn(BaseModel):
    round_number: int
    window_start: Optional[str] = None
    window_end: Optional[str] = None


class ApplyTemplateIn(BaseModel):
    template_id: str
    apply_deadline: Optional[str] = None
    oa_window_start: Optional[str] = None
    oa_window_end: Optional[str] = None
    round_dates: List[RoundDatesIn] = Field(default_factory=list)


class DriveTemplateRoundIn(BaseModel):
    round_number: int = Field(ge=1)
    round_type: str
    mode: str

    @field_validator("round_type")
    @classmethod
    def _rt(cls, v: str) -> str:
        if v not in ROUND_TYPES:
            raise ValueError(f"round_type must be one of {ROUND_TYPES}.")
        return v

    @field_validator("mode")
    @classmethod
    def _rm(cls, v: str) -> str:
        if v not in ROUND_MODES:
            raise ValueError(f"mode must be one of {ROUND_MODES}.")
        return v


class DriveTemplateIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    interview_mode: Optional[str] = None
    rounds_json: List[DriveTemplateRoundIn] = Field(default_factory=list)
    default_min_cgpa: Optional[float] = Field(default=None, ge=0, le=10)
    default_eligible_branches: Optional[List[str]] = None

    @field_validator("interview_mode")
    @classmethod
    def _im(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and v not in JOB_INTERVIEW_MODES:
            raise ValueError(f"interview_mode must be one of {JOB_INTERVIEW_MODES}.")
        return v

    @model_validator(mode="after")
    def _seq(self) -> "DriveTemplateIn":
        nums = sorted(r.round_number for r in self.rounds_json)
        if nums and nums != list(range(1, len(nums) + 1)):
            raise ValueError("Template round numbers must be a gap-free 1..N sequence.")
        return self


class DriveTemplateOut(BaseModel):
    id: str
    company_id: str
    name: str
    interview_mode: Optional[str] = None
    rounds_json: List[Dict[str, Any]] = Field(default_factory=list)
    default_min_cgpa: Optional[float] = None
    default_eligible_branches: List[str] = Field(default_factory=list)
    created_at: str
    updated_at: str


class RoundStatusUpdateIn(BaseModel):
    """The manual shortlist/reject action — the ONLY thing that ever moves
    an application_round_results row off 'pending'."""
    status: str

    @field_validator("status")
    @classmethod
    def _s(cls, v: str) -> str:
        if v not in ("shortlisted", "rejected"):
            raise ValueError("status must be 'shortlisted' or 'rejected'.")
        return v


class RoundApplicantOut(BaseModel):
    """One row of a company's ranked list for a single round of a drive."""
    application_id: str
    student_id: str
    student_name: Optional[str] = None
    student_email: Optional[str] = None
    applied_at: str
    round_status: str            # pending | shortlisted | rejected
    round_score: Optional[float] = None
    # Job-scoped composite / placement probability for context.
    placement_probability: Optional[float] = None
    weighted_composite: Optional[float] = None
    has_analysis: bool = False
    decided_at: Optional[str] = None


class CompanyFunnelOut(BaseModel):
    """Aggregate counts for the company Dashboard funnel."""
    new_applications: int = 0
    shortlisted: int = 0
    in_interview: int = 0
    hired: int = 0
