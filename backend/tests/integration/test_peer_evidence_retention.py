"""PeerMeet: old chat evidence on safety reports is deleted, the report itself is kept."""
from datetime import timedelta

import pytest

from app.services import maintenance_state, peer_safety
from peer_support import iso, now

SECRET = "test-shared-secret"
AUTH = {"Authorization": f"Bearer {SECRET}"}
EVIDENCE = {"lines": [{"who": "a", "text": "hello"}]}


@pytest.fixture
def env2(env, monkeypatch):
    monkeypatch.delenv("PEER_EVIDENCE_RETENTION_DAYS", raising=False)
    return env


def report(env, rid, *, status="dismissed", age_days=100, reviewed_days_ago=None, evidence=EVIDENCE):
    row = {
        "id": rid, "reporter_id": f"r-{rid}", "reported_id": f"x-{rid}", "room_id": f"room-{rid}",
        "reason": "harassment", "details": "rude", "status": status, "source": "meeting",
        "evidence": evidence, "created_at": iso(now() - timedelta(days=age_days)),
        "resolution_note": "checked",
    }
    if reviewed_days_ago is not None:
        row["reviewed_at"] = iso(now() - timedelta(days=reviewed_days_ago))
    env.db.tables.setdefault("peer_user_reports", []).append(row)
    return row


def maintain(env):
    r = env.client.post("/internal/peer/maintenance", headers=AUTH)
    assert r.status_code == 200, r.text
    return r.json()


# ── the purge itself ─────────────────────────────────────────────────────────
def test_resolved_reports_past_the_period_lose_only_their_evidence(env2):
    row = report(env2, "a", reviewed_days_ago=95)
    assert peer_safety.purge_old_peer_evidence(90) == 1
    assert row["evidence"] is None
    assert (row["reason"], row["details"], row["status"], row["resolution_note"], row["reporter_id"]) == (
        "harassment", "rude", "dismissed", "checked", "r-a")
    assert row["created_at"] and row["reviewed_at"]


def test_open_and_reviewing_reports_keep_their_evidence_however_old(env2):
    old_open = report(env2, "o", status="open", age_days=400)
    old_reviewing = report(env2, "v", status="reviewing", age_days=400)
    assert peer_safety.purge_old_peer_evidence(90) == 0
    assert old_open["evidence"] and old_reviewing["evidence"]


def test_the_period_runs_from_the_later_of_filing_and_resolution(env2):
    resolved_yesterday = report(env2, "late", age_days=300, reviewed_days_ago=1)
    resolved_long_ago = report(env2, "old", age_days=300, reviewed_days_ago=120)
    never_reviewed = report(env2, "nr", status="actioned", age_days=120)           # resolved but no timestamp: filing date
    young = report(env2, "young", age_days=10, reviewed_days_ago=2)
    assert peer_safety.purge_old_peer_evidence(90) == 2
    assert resolved_yesterday["evidence"] and young["evidence"]
    assert resolved_long_ago["evidence"] is None and never_reviewed["evidence"] is None


def test_rows_without_evidence_are_not_touched(env2):
    row = report(env2, "n", evidence=None, reviewed_days_ago=100)
    before = dict(row)
    assert peer_safety.purge_old_peer_evidence(90) == 0
    assert row == before


def test_a_run_clears_at_most_one_batch_and_the_next_run_continues(env2, monkeypatch):
    monkeypatch.setattr(peer_safety, "EVIDENCE_PURGE_BATCH", 3)
    for i in range(5):
        report(env2, f"b{i}", age_days=200 + i, reviewed_days_ago=150)
    assert peer_safety.purge_old_peer_evidence(90) == 3
    assert peer_safety.purge_old_peer_evidence(90) == 2
    assert peer_safety.purge_old_peer_evidence(90) == 0


@pytest.mark.parametrize("value,expected", [(None, 90), ("", 90), ("45", 45), ("3", 7), ("0", 7), ("-5", 7), ("abc", 90)])
def test_retention_setting_default_minimum_and_bad_values(monkeypatch, value, expected):
    if value is None:
        monkeypatch.delenv("PEER_EVIDENCE_RETENTION_DAYS", raising=False)
    else:
        monkeypatch.setenv("PEER_EVIDENCE_RETENTION_DAYS", value)
    assert peer_safety.evidence_retention_days() == expected


def test_a_period_below_the_minimum_is_raised_even_when_passed_directly(env2):
    row = report(env2, "m", age_days=100, reviewed_days_ago=3)     # resolved 3 days ago
    assert peer_safety.purge_old_peer_evidence(1) == 0              # 1 day is raised to 7
    assert row["evidence"]


# ── wired into maintenance, about once an hour ──────────────────────────────
def test_maintenance_clears_evidence_and_reports_the_count(env2):
    report(env2, "w", reviewed_days_ago=100)
    out = maintain(env2)
    assert out["evidence_cleared"] == 1 and out["evidence_purge_ran"] is True
    assert env2.db.one("peer_user_reports", id="w")["evidence"] is None


def test_maintenance_runs_the_purge_only_about_once_an_hour(env2):
    first = report(env2, "h1", reviewed_days_ago=100)
    assert maintain(env2)["evidence_cleared"] == 1
    second = report(env2, "h2", reviewed_days_ago=100)
    again = maintain(env2)                                          # five minutes later: not due
    assert again["evidence_cleared"] == 0 and again["evidence_purge_ran"] is False
    assert second["evidence"]
    env2.db.one("maintenance_job_runs", job=EVENT)["last_run_at"] = iso(now() - timedelta(minutes=61))
    assert maintain(env2)["evidence_cleared"] == 1 and second["evidence"] is None
    assert first["evidence"] is None


EVENT = "peer_evidence_purge"


def test_two_calls_in_the_same_moment_only_one_runs_the_purge(env2):
    report(env2, "p", reviewed_days_ago=100)
    a = maintenance_state.claim_job(EVENT, timedelta(hours=1))
    b = maintenance_state.claim_job(EVENT, timedelta(hours=1))
    assert (a, b) == (True, False)


def test_a_failing_purge_never_stops_reminders_and_is_retried_next_run(env2, monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("db down")

    real = peer_safety.purge_old_peer_evidence
    monkeypatch.setattr(peer_safety, "purge_old_peer_evidence", boom)
    out = maintain(env2)
    assert out["evidence_cleared"] == 0 and "tickets_expired" in out and "reminders_sent" in out
    monkeypatch.setattr(peer_safety, "purge_old_peer_evidence", real)
    report(env2, "r", reviewed_days_ago=100)
    assert maintain(env2)["evidence_cleared"] == 1                  # the claim was released, so it ran again


def test_without_the_state_table_it_falls_back_to_the_first_minutes_of_the_hour(env2, monkeypatch):
    from datetime import datetime, timezone
    from postgrest.exceptions import APIError

    class NoTable:
        def table(self, _name):
            raise APIError({"code": "PGRST205", "message": "Could not find the table", "details": None, "hint": None})

    monkeypatch.setattr(maintenance_state, "db_client", NoTable())
    at = lambda minute: datetime(2026, 12, 3, 10, minute, tzinfo=timezone.utc)
    assert maintenance_state.claim_job(EVENT, timedelta(hours=1), at(2)) is True
    assert maintenance_state.claim_job(EVENT, timedelta(hours=1), at(30)) is False


def test_other_database_errors_are_not_hidden_by_the_fallback(env2):
    from datetime import datetime, timezone
    env2.db.fail_tables.setdefault("update", set()).add("maintenance_job_runs")
    with pytest.raises(Exception):
        maintenance_state.claim_job(EVENT, timedelta(hours=1), datetime(2026, 12, 3, 10, 2, tzinfo=timezone.utc))


def test_the_maintenance_counts_say_whether_email_is_configured(env2, monkeypatch):
    monkeypatch.delenv("RESEND_API_KEY", raising=False)
    monkeypatch.delenv("OA_EMAIL_FROM", raising=False)
    assert maintain(env2)["email_configured"] is False
    monkeypatch.setenv("RESEND_API_KEY", "k")
    monkeypatch.setenv("OA_EMAIL_FROM", "a@b.dev")
    assert maintain(env2)["email_configured"] is True
