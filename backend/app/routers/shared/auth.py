"""Auth router — signup · login · logout · forgot · otp · reset · profile.

Conventions
-----------
* Database columns are snake_case  (first_name, last_name).
* Frontend/JSON payloads are camelCase  (firstName, lastName).
* `map_profile` converts DB row → frontend-friendly dict.
"""

import logging
import time
from typing import Optional

from fastapi import APIRouter, Header, HTTPException, Depends
from supabase_auth.errors import AuthApiError, AuthWeakPasswordError
from postgrest.exceptions import APIError

from ...deps import supabase, admin_client, get_current_user, is_currently_blocked, block_message
from ...schemas import (
    AuthIn, SignupIn, UserOut, SessionOut,
    ForgotIn, VerifyOtpIn, ResetIn, ProfileUpdateIn, RefreshIn,
    CompanySignupIn, OAuthSessionIn, SetPasswordIn,
)
from ...crud import (
    upsert_profile, get_profile_by_id, update_profile, get_profile_by_email,
    create_company, get_company_by_owner_id,
)
from ...services.admin.events import log_event
from ...services.college import membership

log = logging.getLogger(__name__)
router = APIRouter(prefix="/auth", tags=["auth"])

# Roles a person may obtain by signing up themselves. `admin` and `college`
# accounts are provisioned (admin API / provision_admin.py), never self-created:
# a College account is a tenant of one college's data and an Admin sees the whole
# platform, so neither can hinge on a role string the client (or the editable
# user_metadata on its Supabase user) supplies.
PUBLIC_SIGNUP_ROLES = ("candidate", "company")

INVALID_ADMIN_LOGIN = "Invalid email or password."


def _reject_non_public_role(role: str) -> None:
    if role not in PUBLIC_SIGNUP_ROLES:
        raise HTTPException(
            status_code=403,
            detail="Admin and College accounts are created by the Mirracle team, "
                   "not through public signup. Sign in if you already have an account.",
        )


# ── Helpers ────────────────────────────────────────────────────────────

def portal_for(row: dict) -> str:
    """The portal an account belongs in. `is_super_admin` only means anything on
    an Admin profile, matching require_admin_role."""
    role = row.get("role", "candidate")
    return "super_admin" if role == "admin" and row.get("is_super_admin") else role


def map_profile(row: dict) -> dict:
    """Convert a DB profiles row (snake_case) to the UserOut shape (camelCase)."""
    return {
        "id": row.get("id", ""),
        "email": row.get("email", ""),
        "role": row.get("role", "candidate"),
        "portal": portal_for(row),
        "name": row.get("name") or "",
        "firstName": row.get("first_name") or "",
        "lastName": row.get("last_name") or "",
        "onboarded": bool(row.get("onboarded", False)),
        "skills": row.get("skills") or [],
        "interestedRoles": row.get("interested_roles") or [],
        "collegeName": row.get("college_name"),
        "graduationYear": row.get("graduation_year"),
        "domain": row.get("domain"),
        "collegeId": row.get("college_id"),
        "degree": row.get("degree"),
        "branch": row.get("branch"),
        "cgpa": (float(row["cgpa"]) if row.get("cgpa") is not None else None),
        "nationality": row.get("nationality"),
        "needsSponsorship": row.get("needs_sponsorship"),
        "sponsorshipCountry": row.get("sponsorship_country"),
        "gender": row.get("gender"),
        "preferredLocations": row.get("preferred_locations") or [],
        "willingToRelocate": row.get("willing_to_relocate"),
    }


def _check_signup_conflict(email: str, role: str) -> None:
    """Reject signup if this email is already registered under a different role."""
    try:
        existing = get_profile_by_email(email)
    except APIError as e:
        log.warning("Profile lookup by email failed for %s: %s", email, e)
        return
    if existing and existing.get("role") and existing["role"] != role:
        # Naming the role helps someone at the wrong signup page, but this is
        # unauthenticated: it must not confirm which addresses are privileged.
        if existing["role"] not in PUBLIC_SIGNUP_ROLES:
            raise HTTPException(status_code=409, detail="This email is already registered.")
        raise HTTPException(
            status_code=409,
            detail=f"This email is already registered as a {existing['role']} account.",
        )


def _ensure_profile(user_id: str, email: str, role: str,
                     name: str = "", first_name: str = "",
                     last_name: str = "", college_id: Optional[str] = None) -> dict:
    """Get existing profile or create one. Returns the DB row dict.

    Self-heal only ever creates a public-signup role. `role` here can come from
    the request body or from the token's editable user_metadata, so a missing
    profile plus a privileged role is refused (403) rather than created.

    `college_id` comes from the token's own user_metadata, which the account
    holder can edit, so it is only believed when that college's roster really
    holds this email (services/college/membership.py) — the thing a TPO's
    onboarding invite is built from. It only ever fills in a BRAND-NEW profile,
    never moves an existing one."""
    profile = get_profile_by_id(user_id)
    if profile:
        return profile
    role = role or "candidate"
    _reject_non_public_role(role)
    college_id = membership.trusted_invite_college(college_id, email) if role == "candidate" else None
    # Auto-create (self-heal) a missing profile row
    return upsert_profile(user_id, {
        "email": email,
        "role": role,
        "name": name,
        "first_name": first_name,
        "last_name": last_name,
        **({"college_id": college_id} if college_id else {}),
    }) or {}


def _reject_if_blocked_and_log(profile: Optional[dict], role: str) -> None:
    """Same block check `get_current_user` enforces on every later request,
    run here too so a blocked account gets a clear answer AT sign-in instead
    of a confusing failure on its first subsequent call — and so the attempt
    itself is recorded (feeds the "blocked-login attempts" alert)."""
    if not profile or not is_currently_blocked(profile):
        return
    log_event(
        "user_login", actor_user_id=profile.get("id"), actor_role=role,
        actor_label=profile.get("email"), result="failure",
        metadata={"reason": "blocked"},
    )
    raise HTTPException(status_code=403, detail=block_message(profile))


PASSWORD_MIN_LENGTH = 8
PASSWORD_MAX_LENGTH = 128


def _enforce_password_policy(password: str) -> None:
    """Server-side password policy for the set-password / reset endpoints (the last step of a
    TPO or Admin invitation link), so the API cannot be called directly with a weaker one than
    the forms allow. 400, like the existing weak-password responses."""
    if not (PASSWORD_MIN_LENGTH <= len(password) <= PASSWORD_MAX_LENGTH):
        raise HTTPException(
            status_code=400,
            detail=f"Password must be {PASSWORD_MIN_LENGTH}-{PASSWORD_MAX_LENGTH} characters.",
        )


def _set_password_with_retry(user_id: str, password: str) -> None:
    """Set a user's password via the service-role admin API.

    Uses `admin_client` (never `supabase`/`auth_client`): the shared auth
    client's `Authorization` header gets rewritten to the last signed-in
    user's JWT by supabase-py's auth-state listener, which made
    admin.update_user_by_id intermittently return 403 "User not allowed"
    depending on which request touched the client last. `admin_client` is
    only ever used for admin calls, so its header stays the service-role key.

    The short retry is kept only for genuinely transient upstream 5xx/network
    blips; a real permanent failure (weak password, bad user id) fails
    identically every attempt and still raises after the last one."""
    delays = [1, 2, 4]
    for i, delay in enumerate(delays):
        try:
            admin_client.auth.admin.update_user_by_id(user_id, {"password": password})
            return
        except AuthApiError:
            if i == len(delays) - 1:
                raise
            time.sleep(delay)


# ── POST /auth/signup ──────────────────────────────────────────────────

@router.post("/signup", response_model=SessionOut)
def signup(payload: SignupIn):
    _reject_non_public_role(payload.role)
    first = payload.resolved_first_name or ""
    last = payload.resolved_last_name or ""

    _check_signup_conflict(payload.email, payload.role)

    try:
        res = supabase.auth.sign_up({
            "email": payload.email,
            "password": payload.password,
            "options": {
                "data": {
                    "role": payload.role,
                    "name": payload.name or f"{first} {last}".strip(),
                    "firstName": first,
                    "lastName": last,
                }
            },
        })
    except AuthWeakPasswordError as e:
        raise HTTPException(status_code=400, detail=e.message)
    except AuthApiError as e:
        raise HTTPException(status_code=400, detail=e.message)

    user = res.user
    if not user:
        raise HTTPException(status_code=400, detail="Signup failed.")

    session = res.session  # None when email-confirm is ON

    # Persist profile row in public.profiles
    try:
        profile = upsert_profile(user.id, {
            "email": payload.email,
            "role": payload.role,
            "name": payload.name or f"{first} {last}".strip(),
            "first_name": first,
            "last_name": last,
        })
    except APIError as e:
        log.warning("Profile upsert failed for %s: %s", user.id, e)
        profile = None

    return {
        "user": map_profile(profile) if profile else {
            "id": user.id, "email": payload.email, "role": payload.role, "portal": payload.role,
            "name": payload.name or "", "firstName": first, "lastName": last,
            "onboarded": False,
        },
        "token": session.access_token if session else "",
        "refreshToken": session.refresh_token if session else "",
        "expiresAt": str(session.expires_at) if session and session.expires_at else "",
    }


# ── POST /auth/company-signup ───────────────────────────────────────────

@router.post("/company-signup")
def company_signup(payload: CompanySignupIn):
    """Atomic HR account + company registration. No institutional-email
    restriction — any valid email is accepted for company accounts."""
    _check_signup_conflict(payload.email, "company")

    try:
        res = supabase.auth.sign_up({
            "email": payload.email,
            "password": payload.password,
            "options": {
                "data": {
                    "role": "company",
                    "name": f"{payload.first_name} {payload.last_name}".strip(),
                    "firstName": payload.first_name,
                    "lastName": payload.last_name,
                }
            },
        })
    except AuthWeakPasswordError as e:
        raise HTTPException(status_code=400, detail=e.message)
    except AuthApiError as e:
        raise HTTPException(status_code=400, detail=e.message)

    user = res.user
    if not user:
        raise HTTPException(status_code=400, detail="Signup failed.")

    session = res.session  # None when email-confirm is ON

    try:
        profile = upsert_profile(user.id, {
            "email": payload.email,
            "role": "company",
            "name": f"{payload.first_name} {payload.last_name}".strip(),
            "first_name": payload.first_name,
            "last_name": payload.last_name,
        })
    except APIError as e:
        log.warning("Profile upsert failed for %s: %s", user.id, e)
        profile = None

    # The company row is not optional — an HR account with no company is
    # unusable and there is no other code path that can create one later
    # (name/industry/size are only ever collected here). So this is a hard
    # failure, with a short retry for the same transient APIError flakiness
    # `_set_password_with_retry` already guards against, and a reconcile read
    # in case an earlier attempt actually landed despite raising.
    company = get_company_by_owner_id(user.id)
    if company is None:
        company_payload = {
            "name": payload.company_name,
            "industry": payload.industry,
            "size": payload.size,
            "hiring_domains": payload.hiring_domains,
        }
        for i, delay in enumerate((1, 2, 4)):
            try:
                company = create_company(user.id, company_payload)
                break
            except APIError as e:
                log.warning("Company creation attempt %d failed for %s: %s", i + 1, user.id, e)
                time.sleep(delay)
        if company is None:
            company = get_company_by_owner_id(user.id)
    if company is None:
        raise HTTPException(
            status_code=502,
            detail="Your account was created but company setup failed. "
                   "Please sign in and try again, or contact support.",
        )

    return {
        "user": map_profile(profile) if profile else {
            "id": user.id, "email": payload.email, "role": "company", "portal": "company",
            "name": f"{payload.first_name} {payload.last_name}".strip(),
            "firstName": payload.first_name, "lastName": payload.last_name,
            "onboarded": False,
        },
        "token": session.access_token if session else "",
        "refreshToken": session.refresh_token if session else "",
        "expiresAt": str(session.expires_at) if session and session.expires_at else "",
        "company": company,
    }


# ── POST /auth/login ──────────────────────────────────────────────────

@router.post("/login", response_model=SessionOut)
def login(payload: AuthIn):
    try:
        res = supabase.auth.sign_in_with_password({
            "email": payload.email,
            "password": payload.password,
        })
    except AuthApiError as e:
        # Every failure at the Admin sign-in reads the same: Supabase's own text
        # can distinguish a real account ("Email not confirmed") from a wrong guess.
        if payload.role == "admin":
            raise HTTPException(status_code=401, detail=INVALID_ADMIN_LOGIN)
        raise HTTPException(status_code=400, detail=e.message)

    session = res.session
    if not session:
        raise HTTPException(status_code=400, detail="Login failed: no session.")

    user = session.user

    # Ensure a profile row exists (self-heal if it was never created)
    try:
        profile = _ensure_profile(
            user.id,
            email=user.email or payload.email,
            role=payload.role,
        )
    except APIError as e:
        log.warning("Profile lookup/create failed for %s: %s", user.id, e)
        profile = None

    if payload.role == "admin" and (not profile or profile.get("role") != "admin"):
        raise HTTPException(status_code=403, detail="This account does not have access to the Admin Portal.")
    if profile and profile.get("role") and profile["role"] != payload.role:
        raise HTTPException(
            status_code=403,
            detail=f"This account is registered as a {profile['role']} account, not {payload.role}.",
        )
    _reject_if_blocked_and_log(profile, payload.role)
    log_event("user_login", actor_user_id=user.id, actor_role=payload.role, actor_label=user.email)

    return {
        "user": map_profile(profile) if profile else {
            "id": user.id, "email": user.email or payload.email,
            "role": payload.role, "portal": payload.role, "name": "", "firstName": "",
            "lastName": "", "onboarded": False,
        },
        "token": session.access_token,
        "refreshToken": session.refresh_token,
        "expiresAt": str(session.expires_at) if session.expires_at else "",
    }


# ── POST /auth/refresh ─────────────────────────────────────────────────

@router.post("/refresh", response_model=SessionOut)
def refresh_session_route(payload: RefreshIn):
    """Exchange a refresh_token for a new access_token, called by the
    frontend's request() client when an API call comes back 401 with an
    expired-JWT error, so a stale session doesn't just die."""
    try:
        res = supabase.auth.refresh_session(payload.refreshToken)
    except AuthApiError as e:
        raise HTTPException(status_code=401, detail=e.message)

    session = res.session
    if not session:
        raise HTTPException(status_code=401, detail="Refresh failed: no session.")

    user = session.user
    role = (user.user_metadata or {}).get("role", "candidate")

    try:
        profile = _ensure_profile(user.id, email=user.email or "", role=role)
    except APIError as e:
        log.warning("Profile lookup/create failed for %s: %s", user.id, e)
        profile = None
    # A block must actually revoke access, not just stop new sign-ins: a
    # blocked user's stale access token would otherwise keep refreshing
    # forever (their very next real API call still 403s via get_current_user,
    # but there's no reason to hand out a fresh token here either).
    if profile and is_currently_blocked(profile):
        raise HTTPException(status_code=403, detail=block_message(profile))

    return {
        "user": map_profile(profile) if profile else {
            "id": user.id, "email": user.email or "", "role": role, "portal": role,
            "name": "", "firstName": "", "lastName": "", "onboarded": False,
        },
        "token": session.access_token,
        "refreshToken": session.refresh_token,
        "expiresAt": str(session.expires_at) if session.expires_at else "",
    }


# ── POST /auth/oauth-session ────────────────────────────────────────────

@router.post("/oauth-session", response_model=SessionOut)
def oauth_session_route(payload: OAuthSessionIn):
    """Complete a Google (or other Supabase OAuth provider) sign-in. The
    frontend already has a valid Supabase session from its own client-side
    OAuth redirect (Supabase JS handles that hop directly with Google) —
    this verifies that token, creates the profiles row on first sign-in
    (same self-heal as email/password), and returns the same SessionOut
    shape used everywhere else in the app."""
    try:
        res = supabase.auth.get_user(payload.accessToken)
    except AuthApiError as e:
        raise HTTPException(status_code=401, detail=f"Invalid token: {e.message}")

    if not res or not res.user:
        raise HTTPException(status_code=401, detail="Invalid token")

    user = res.user
    if not user.email:
        raise HTTPException(status_code=400, detail="Google account has no email.")

    meta = user.user_metadata or {}
    full_name = meta.get("full_name") or meta.get("name") or ""
    name_parts = full_name.split(" ", 1)
    first = name_parts[0] if name_parts else ""
    last = name_parts[1] if len(name_parts) > 1 else ""

    _check_signup_conflict(user.email, payload.role)

    try:
        profile = _ensure_profile(
            user.id, email=user.email, role=payload.role,
            name=full_name, first_name=first, last_name=last,
        )
    except APIError as e:
        log.warning("Profile lookup/create failed for %s: %s", user.id, e)
        profile = None

    if profile and profile.get("role") and profile["role"] != payload.role:
        raise HTTPException(
            status_code=403,
            detail=f"This account is registered as a {profile['role']} account, not {payload.role}.",
        )
    _reject_if_blocked_and_log(profile, payload.role)
    log_event("user_login", actor_user_id=user.id, actor_role=payload.role, actor_label=user.email)

    return {
        "user": map_profile(profile) if profile else {
            "id": user.id, "email": user.email, "role": payload.role, "portal": payload.role,
            "name": full_name, "firstName": first, "lastName": last,
            "onboarded": False,
        },
        "token": payload.accessToken,
        "refreshToken": payload.refreshToken,
        "expiresAt": payload.expiresAt,
    }


# ── POST /auth/logout ─────────────────────────────────────────────────

@router.post("/logout")
def logout(authorization: Optional[str] = Header(None)):
    """Revoke this session at Supabase, so neither its refresh token nor (once
    get_current_user next checks it) its access token works any more. Clearing
    the browser's copy alone would leave a copied token usable until it expired.

    Always answers ok: an already-dead token has nothing left to revoke, and the
    client clears its own session regardless."""
    if authorization and authorization.startswith("Bearer "):
        try:
            admin_client.auth.admin.sign_out(authorization.split(" ", 1)[1], "local")
        except Exception as e:
            log.warning("Session revocation failed at logout (%s)", type(e).__name__)
    return {"ok": True}


# ── POST /auth/forgot ─────────────────────────────────────────────────

@router.post("/forgot")
def forgot_password(payload: ForgotIn):
    try:
        supabase.auth.reset_password_for_email(payload.email)
    except AuthApiError as e:
        raise HTTPException(status_code=400, detail=e.message)
    return {"ok": True}


# ── POST /auth/otp/verify ─────────────────────────────────────────────

@router.post("/otp/verify", response_model=SessionOut)
def verify_otp(payload: VerifyOtpIn):
    # This endpoint only ever verifies signup confirmation codes — password
    # recovery is a link-based flow (see /auth/forgot) and never lands here.
    # Depending on the project's "Confirm email" template, Supabase classifies
    # the first email as type "signup" or "email", so both are tried; "recovery"
    # is deliberately NOT tried, so a stray recovery code can't be silently
    # consumed here and a bad signup code fails cleanly.
    res = None
    last_error: Exception | None = None
    for otp_type in ("signup", "email"):
        try:
            res = supabase.auth.verify_otp({
                "email": payload.email,
                "token": payload.code,
                "type": otp_type,
            })
            break  # first success wins
        except Exception as e:
            last_error = e
            continue

    if res is None:
        log.info("OTP verify failed for %s: %s", payload.email, last_error)
        raise HTTPException(status_code=400, detail="Invalid or expired code.")

    session = res.session
    if not session:
        return {
            "user": {"id": "", "email": payload.email, "role": "candidate", "portal": "candidate",
                      "name": "", "firstName": "", "lastName": "", "onboarded": False},
            "token": "", "refreshToken": "", "expiresAt": "",
        }

    user = session.user
    role = (user.user_metadata or {}).get("role", "candidate")

    try:
        profile = _ensure_profile(user.id, email=user.email or payload.email, role=role)
    except APIError as e:
        log.warning("Profile lookup/create failed for %s: %s", user.id, e)
        profile = None

    return {
        "user": map_profile(profile) if profile else {
            "id": user.id, "email": user.email or payload.email, "role": role, "portal": role,
            "name": "", "firstName": "", "lastName": "", "onboarded": False,
        },
        "token": session.access_token,
        "refreshToken": session.refresh_token,
        "expiresAt": str(session.expires_at) if session.expires_at else "",
    }


# ── POST /auth/otp/resend ─────────────────────────────────────────────

@router.post("/otp/resend")
def resend_otp(payload: ForgotIn):
    """Re-send the signup confirmation code. (Password-reset codes are
    re-sent by calling /auth/forgot again.)"""
    try:
        supabase.auth.resend({"type": "signup", "email": payload.email})
    except AuthApiError as e:
        raise HTTPException(status_code=400, detail=e.message)
    return {"ok": True}


# ── POST /auth/reset ──────────────────────────────────────────────────

@router.post("/reset")
def reset_password(payload: ResetIn):
    _enforce_password_policy(payload.password)
    # Verify the recovery token the same way get_current_user does — a real
    # signature/expiry check against Supabase. The old code just decoded the
    # JWT payload segment for `sub` without verifying anything, so any
    # JWT-shaped string with a `sub` claim could reset any account's password.
    try:
        res = supabase.auth.get_user(payload.token)
    except AuthApiError as e:
        raise HTTPException(status_code=400, detail=f"Invalid reset token: {e.message}")
    if not res or not res.user:
        raise HTTPException(status_code=400, detail="Invalid or expired reset token.")
    user_id = res.user.id

    try:
        _set_password_with_retry(user_id, payload.password)
    except AuthApiError as e:
        raise HTTPException(status_code=400, detail=e.message)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Password reset failed: {e}")

    return {"ok": True}


# ── POST /auth/set-password ─────────────────────────────────────────────

@router.post("/set-password")
def set_password_route(
    payload: SetPasswordIn,
    current_user: dict = Depends(get_current_user),
):
    """One-time password set for the currently authenticated account —
    used right after Google sign-in, since OAuth accounts never have a
    password at all until this runs."""
    _enforce_password_policy(payload.password)
    try:
        _set_password_with_retry(current_user["id"], payload.password)
    except AuthWeakPasswordError as e:
        raise HTTPException(status_code=400, detail=e.message)
    except AuthApiError as e:
        raise HTTPException(status_code=400, detail=e.message)
    return {"ok": True}


# ── GET /auth/profile ───────────────────────────────────────────────────

@router.get("/profile", response_model=UserOut)
def get_profile_route(current_user: dict = Depends(get_current_user)):
    """Used by /auth/confirm (Supabase's legacy hash-based email-confirmation
    redirect, which also handles a College TPO's onboarding-invite link) to
    fetch the profile for a freshly-verified access token."""
    meta = current_user.get("_meta") or {}
    profile = _ensure_profile(
        current_user["id"], email=current_user["email"], role=current_user.get("role", "candidate"),
        name=meta.get("name") or "", college_id=meta.get("collegeId"),
    )
    return map_profile(profile)


# ── PATCH /auth/profile ───────────────────────────────────────────────

@router.patch("/profile", response_model=UserOut)
def update_profile_route(
    payload: ProfileUpdateIn,
    current_user: dict = Depends(get_current_user),
):
    user_id = current_user["id"]
    email = current_user["email"]
    role = current_user.get("role", "candidate")

    # Build the DB update dict (camelCase → snake_case)
    update_data: dict = {}
    if payload.name is not None:
        update_data["name"] = payload.name
    if payload.firstName is not None:
        update_data["first_name"] = payload.firstName
    if payload.lastName is not None:
        update_data["last_name"] = payload.lastName
    if payload.onboarded is not None:
        update_data["onboarded"] = payload.onboarded
    if payload.skills is not None:
        update_data["skills"] = payload.skills
    if payload.interestedRoles is not None:
        update_data["interested_roles"] = payload.interestedRoles
    if payload.collegeName is not None:
        update_data["college_name"] = payload.collegeName
    if payload.graduationYear is not None:
        update_data["graduation_year"] = payload.graduationYear
    if payload.domain is not None:
        if payload.domain not in ("tech", "non-tech"):
            raise HTTPException(status_code=422, detail="domain must be 'tech' or 'non-tech'.")
        update_data["domain"] = payload.domain
    if payload.degree is not None:
        update_data["degree"] = payload.degree
    if payload.branch is not None:
        update_data["branch"] = payload.branch
    # ── Stable candidate identity (job_drives_migration.sql, 1.6) ──
    if payload.cgpa is not None:
        update_data["cgpa"] = payload.cgpa
    if payload.nationality is not None:
        update_data["nationality"] = payload.nationality
    if payload.needsSponsorship is not None:
        update_data["needs_sponsorship"] = payload.needsSponsorship
    if payload.sponsorshipCountry is not None:
        update_data["sponsorship_country"] = payload.sponsorshipCountry
    if payload.gender is not None:
        update_data["gender"] = payload.gender
    if payload.preferredLocations is not None:
        update_data["preferred_locations"] = payload.preferredLocations
    if payload.willingToRelocate is not None:
        update_data["willing_to_relocate"] = payload.willingToRelocate

    try:
        existing = get_profile_by_id(user_id)
        if payload.collegeName is not None:
            # `profiles.college_id` is the tenant key, so the name a user types never moves it on its own:
            # see services/college/membership.py for exactly when a candidate may link themselves.
            try:
                linked = membership.college_for_self_report(existing or {"role": role}, email, payload.collegeName)
            except APIError as e:
                log.warning("Could not resolve a college for %s: %s", user_id, e)
                linked = None
            if linked:
                update_data["college_id"] = linked
        if existing:
            # Normal partial update
            profile = update_profile(user_id, update_data)
        else:
            # Self-heal: create the row first, then apply updates. `role` comes
            # from the token's editable user_metadata, so it must be a public one.
            _reject_non_public_role(role)
            profile = upsert_profile(user_id, {
                "email": email,
                "role": role,
                **update_data,
            })
    except APIError as e:
        log.warning("Profile update failed for %s: %s", user_id, e)
        raise HTTPException(status_code=400, detail=f"Database error: {e.message}")

    if not profile:
        raise HTTPException(status_code=400, detail="Failed to update profile.")

    return map_profile(profile)
