"""Who may be linked to a college: the ONE place that decides what sets `profiles.college_id`.

A profile's `college_id` is a tenant key. It decides which college's restricted jobs and campus drives a
candidate sees and applies to, and (for a TPO) which college's roster they manage. So it is never a
free-text, user-chosen value for a college that has someone responsible for it:

  * A college counts as MANAGED when it has a TPO account or a roster (public.students rows). Joining it
    needs its roster: the candidate's email must be on that college's roster (that is what the TPO's
    onboarding invite is built from), or an admin links them.
  * A college with neither is UNMANAGED (a directory entry nobody administers). A candidate may pick one
    of those for themselves, because nobody's data is behind it.
  * Once a candidate belongs to a managed college it is locked: only an admin or the onboarding invite
    changes it. A TPO's own link is never changed by the TPO (admin-provisioned only).

All lookups use the service client and are keyed by ids, never by anything the caller can widen.
"""
from __future__ import annotations

import logging
from typing import Any, Dict, Optional

from postgrest.exceptions import APIError

from ...crud import _escape_like, create_college, find_college_id_by_name
from ...deps import db_client

log = logging.getLogger(__name__)


def email_on_roster(college_id: Optional[str], email: Optional[str]) -> bool:
    """True when `email` is on this college's TPO-maintained roster (case-insensitive, exact)."""
    mail = (email or "").strip().lower()
    if not college_id or not mail:
        return False
    try:
        rows = (
            db_client.table("students").select("email")
            .eq("college_id", college_id).ilike("email", _escape_like(mail)).limit(5).execute().data or []
        )
    except APIError:
        log.warning("roster lookup failed while checking college membership")
        return False                                       # unsure means NOT a member
    return any((r.get("email") or "").strip().lower() == mail for r in rows)


def college_is_managed(college_id: Optional[str]) -> bool:
    """A college somebody administers: it has a TPO account or any roster row."""
    if not college_id:
        return False
    try:
        tpo = db_client.table("profiles").select("id").eq("role", "college").eq("college_id", college_id).limit(1).execute().data
        if tpo:
            return True
        return bool(db_client.table("students").select("id").eq("college_id", college_id).limit(1).execute().data)
    except APIError:
        log.warning("managed-college lookup failed")
        return True                                        # unsure means protect it


def trusted_invite_college(college_id: Optional[str], email: Optional[str]) -> Optional[str]:
    """The college id an onboarding invite names, but only if that college's roster really holds this
    email. The invite's `collegeId` travels in auth metadata the account holder can edit, so it is never
    believed on its own."""
    return str(college_id) if college_id and email_on_roster(str(college_id), email) else None


def college_for_self_report(profile: Optional[Dict[str, Any]], email: Optional[str], college_name: str) -> Optional[str]:
    """The college id a candidate's own `collegeName` may link them to, or None (keep what they have; the
    name is still saved as text). Never moves a TPO, never leaves a managed college, and never joins a
    managed college without being on its roster."""
    role = (profile or {}).get("role") or "candidate"
    if role != "candidate":
        return None
    current = (profile or {}).get("college_id")
    if current and college_is_managed(current):
        return None
    clean = (college_name or "").strip()
    if not clean:
        return None
    target = find_college_id_by_name(clean)
    if target is None:
        target = create_college(clean)                     # a brand-new name is, by definition, unmanaged
        return target
    if str(target) == str(current):
        return None
    if college_is_managed(target) and not email_on_roster(target, email):
        return None
    return target
