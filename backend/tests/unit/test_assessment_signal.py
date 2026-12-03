"""Unit tests for the online-assessment signal (pure except for the stubbed Supabase table)."""
from types import SimpleNamespace

import pytest

from app.services.candidate import assessment_signal as S


class FakeTable:
    """Tiny Supabase stand-in: selects return whatever `rows` is set to; failures raise an APIError."""
    rows: list = []
    fail = False

    def select(self, *_): return self
    def eq(self, *_): return self
    def limit(self, _): return self

    def execute(self):
        if FakeTable.fail:
            from postgrest.exceptions import APIError
            raise APIError({"message": "down", "code": "XX"})
        return SimpleNamespace(data=list(FakeTable.rows))


@pytest.fixture(autouse=True)
def fake_db(monkeypatch):
    FakeTable.rows = []
    FakeTable.fail = False
    monkeypatch.setattr(S, "db_client", SimpleNamespace(table=lambda _n: FakeTable()))


def attempt(**over):
    base = {
        "id": "att-1", "status": "submitted", "score": 60, "max_score": 100,
        "submitted_at": "2026-12-02T10:00:00Z",
        "tab_switches": 0, "fullscreen_exits": 0, "paste_events": 0,
        "snapshots_no_face": 0, "snapshots_multi_face": 0,
    }
    base.update(over)
    return base


def test_submitted_attempt_becomes_a_scoring_signal():
    FakeTable.rows = [attempt(score=72, max_score=100, tab_switches=3)]
    sig = S.get_assessment_signal("app-1")
    assert sig == {
        "score": 72, "source": "online_assessment", "raw_score": 72.0, "max_score": 100,
        "integrity": {"tab_switches": 3, "fullscreen_exits": 0, "paste_events": 0,
                      "snapshots_no_face": 0, "snapshots_multi_face": 0},
        "submitted_at": "2026-12-02T10:00:00Z",
    }


def test_percent_is_rounded_and_clamped():
    FakeTable.rows = [attempt(score=44.6, max_score=100)]; assert S.get_assessment_signal("x")["score"] == 45
    FakeTable.rows = [attempt(score=2, max_score=3)];      assert S.get_assessment_signal("x")["score"] == 67  # 66.67 -> 67
    FakeTable.rows = [attempt(score=200, max_score=100)];  assert S.get_assessment_signal("x")["score"] == 100
    FakeTable.rows = [attempt(score=-5, max_score=100)];   assert S.get_assessment_signal("x")["score"] == 0


@pytest.mark.parametrize("over", [
    {"status": "in_progress"},        # not yet submitted
    {"score": None},                   # scoring not yet totaled
    {"max_score": 0},                  # empty assessment
    {"max_score": None},               # legacy row
], ids=["in-progress", "no-score", "zero-max", "no-max"])
def test_unusable_attempts_return_none(over):
    FakeTable.rows = [attempt(**over)]
    assert S.get_assessment_signal("app-1") is None


def test_no_attempt_returns_none():
    FakeTable.rows = []
    assert S.get_assessment_signal("app-1") is None


def test_database_errors_return_none_rather_than_raising():
    FakeTable.fail = True
    assert S.get_assessment_signal("app-1") is None
