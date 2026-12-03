# reporting.py
# Delivers a finished interview report to the Mirracle backend. The worker has
# no database access on purpose: it only holds a shared secret that is good for
# this one endpoint, and the backend decides which student the report belongs to
# (from the session it created when the interview started).
import os
import time

import httpx

MAX_ATTEMPTS = 4


def submit_report(payload: dict) -> bool:
    """POST the report; retries with backoff. Returns True on success.

    Blocking by design: call it from sync code (the graph runs in a worker
    thread) or via asyncio.to_thread. The backend upserts by room_id, so a retry
    after a timeout cannot create a duplicate.
    """
    base = (os.getenv("MIRRACLE_WEBHOOK_URL") or "").rstrip("/")
    secret = os.getenv("AI_INTERVIEW_SHARED_SECRET")
    if not base or not secret or not payload.get("room_id"):
        print("Report not submitted: MIRRACLE_WEBHOOK_URL / AI_INTERVIEW_SHARED_SECRET / room_id missing")
        return False

    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            res = httpx.post(
                f"{base}/internal/ai-interview-reports",
                json=payload,
                headers={"Authorization": f"Bearer {secret}"},
                timeout=15.0,
            )
            if res.status_code < 300:
                print(f"Report submitted for {payload['room_id']}")
                return True
            # 4xx other than 429 will not get better by retrying.
            if res.status_code < 500 and res.status_code != 429:
                print(f"Report rejected ({res.status_code}): {res.text[:200]}")
                return False
            print(f"Report submit attempt {attempt}/{MAX_ATTEMPTS} failed: HTTP {res.status_code}")
        except httpx.HTTPError as exc:
            print(f"Report submit attempt {attempt}/{MAX_ATTEMPTS} failed: {exc}")
        if attempt < MAX_ATTEMPTS:
            time.sleep(2 ** attempt)
    return False


def submit_integrity_events(room_id: str, events: list[dict]) -> bool:
    """POST video-check observations (no face, more than one person, camera blocked).

    Same trust model as reports: shared secret, and the backend decides which
    student the room belongs to. The backend also refuses these events unless the
    candidate consented to video analysis. Blocking; call via asyncio.to_thread.
    Observations are time-sensitive and low value on their own, so this retries
    less than a report does.
    """
    base = (os.getenv("MIRRACLE_WEBHOOK_URL") or "").rstrip("/")
    secret = os.getenv("AI_INTERVIEW_SHARED_SECRET")
    if not base or not secret or not room_id or not events:
        return False
    for attempt in range(1, 3):
        try:
            res = httpx.post(
                f"{base}/internal/ai-interview-integrity",
                json={"room_id": room_id, "events": events},
                headers={"Authorization": f"Bearer {secret}"},
                timeout=10.0,
            )
            if res.status_code < 300:
                return True
            if res.status_code < 500 and res.status_code != 429:
                print(f"Integrity events rejected ({res.status_code}): {res.text[:200]}")
                return False
        except httpx.HTTPError as exc:
            print(f"Integrity events attempt {attempt}/2 failed: {exc}")
        if attempt < 2:
            time.sleep(1)
    return False


def submit_turns(room_id: str, turns: list[dict]) -> bool:
    """POST a batch of the real conversation turns (see transcript.py). Blocking; call via asyncio.to_thread.

    The backend upserts by (room_id, turn_index), so resending a batch after a timeout cannot duplicate
    anything. The backend refuses turns unless the candidate consented to audio. A rejected batch is
    reported by status code only: the response can echo the request, which holds what was said.
    """
    base = (os.getenv("MIRRACLE_WEBHOOK_URL") or "").rstrip("/")
    secret = os.getenv("AI_INTERVIEW_SHARED_SECRET")
    if not base or not secret or not room_id or not turns:
        return False
    for attempt in range(1, 4):
        try:
            res = httpx.post(
                f"{base}/internal/ai-interview-turns",
                json={"room_id": room_id, "turns": turns},
                headers={"Authorization": f"Bearer {secret}"},
                timeout=15.0,
            )
            if res.status_code < 300:
                return True
            if res.status_code < 500 and res.status_code != 429:
                print(f"Transcript turns rejected (HTTP {res.status_code})")
                return False
            print(f"Transcript turns attempt {attempt}/3 failed: HTTP {res.status_code}")
        except httpx.HTTPError as exc:
            print(f"Transcript turns attempt {attempt}/3 failed: {type(exc).__name__}")
        if attempt < 3:
            time.sleep(2 ** (attempt - 1))
    return False
