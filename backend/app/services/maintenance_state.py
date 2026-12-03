"""Run a slow scheduled job at most once per interval, even when calls overlap.

The scheduler may call an endpoint every few minutes, and two calls can arrive together. `claim_job`
lets exactly one of them win: it moves `last_run_at` forward with a conditional update (one SQL
statement), and only the caller whose update changed a row may do the work.

Used by PeerMeet maintenance for the hourly evidence purge; any other maintenance endpoint can reuse it.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

from postgrest.exceptions import APIError

from ..deps import db_client

logger = logging.getLogger(__name__)

TABLE = "maintenance_job_runs"
_MISSING_TABLE = {"PGRST205", "42P01"}


def claim_job(job: str, interval: timedelta, now: Optional[datetime] = None) -> bool:
    """True when this caller should run `job` now: it has not run for at least `interval`."""
    now = now or datetime.now(timezone.utc)
    stamp = now.isoformat()
    try:
        won = (
            db_client.table(TABLE).update({"last_run_at": stamp, "updated_at": stamp})
            .eq("job", job).lt("last_run_at", (now - interval).isoformat()).execute().data
        )
        if won:
            return True
        if db_client.table(TABLE).select("job").eq("job", job).execute().data:
            return False                      # it ran recently
        db_client.table(TABLE).insert({"job": job, "last_run_at": stamp}).execute()
        return True                           # first ever run
    except APIError as exc:
        code = str(getattr(exc, "code", "") or "")
        if code == "23505":
            return False                      # another call inserted the first row a moment ago
        if code in _MISSING_TABLE:
            # Migration not applied yet: still run, but only in the first minutes of each interval's hour.
            logger.warning("%s is missing; run db/maintenance_job_runs_migration.sql. Falling back to the clock.", TABLE)
            return now.minute < 5
        raise


def release_job(job: str, interval: timedelta, now: Optional[datetime] = None) -> None:
    """Undo a claim after the job failed, so the next call tries again instead of waiting a full interval."""
    now = now or datetime.now(timezone.utc)
    try:
        db_client.table(TABLE).update({"last_run_at": (now - interval - timedelta(seconds=1)).isoformat()}).eq("job", job).execute()
    except APIError:
        logger.warning("could not release maintenance job %s", job)
