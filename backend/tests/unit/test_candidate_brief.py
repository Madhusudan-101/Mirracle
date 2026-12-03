"""Unit tests for the candidate brief builder."""
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.services.candidate.candidate_brief import (
    _strip_pii,
    _summarize_resume,
    build_candidate_brief,
)


def test_strip_pii_removes_emails_phones_and_urls():
    text = "John Doe john@example.com +91 98765 43210 https://github.com/john Python developer"
    cleaned = _strip_pii(text)
    assert "john@example.com" not in cleaned
    assert "98765" not in cleaned
    assert "https://" not in cleaned
    assert "Python developer" in cleaned


def test_summarize_resume_truncates_long_text():
    text = "Python developer " * 100
    summary = _summarize_resume(text)
    assert len(summary) <= 610  # 600 + "..."
    assert summary.endswith("...")


def test_summarize_resume_short_text_unchanged():
    text = "Experienced Python developer with ML background"
    assert _summarize_resume(text) == text


@patch("app.services.candidate.candidate_brief.db_client")
def test_build_candidate_brief_assembles_all_fields(mock_db):
    def mock_table(name):
        t = SimpleNamespace()
        t.select = lambda *a: t
        t.eq = lambda *a, **kw: t
        t.is_ = lambda *a: t
        t.order = lambda *a, **kw: t
        t.limit = lambda *a: t
        if name == "resume_analyses":
            t.execute = lambda: SimpleNamespace(data=[{"parsed_resume_text": "Python dev with ML skills"}])
        elif name == "ai_voice_interview_reports":
            t.execute = lambda: SimpleNamespace(data=[
                {"topic_ids": ["aiml-overfitting", "aiml-embeddings"]},
                {"topic_ids": ["aiml-data-drift"]},
            ])
        elif name == "ai_voice_interview_sessions":
            t.execute = lambda: SimpleNamespace(data=[{"id": "s1"}, {"id": "s2"}, {"id": "s3"}])
        else:
            t.execute = lambda: SimpleNamespace(data=[])
        return t

    mock_db.table = mock_table

    brief = build_candidate_brief("stu-1", "ai_ml")
    assert brief["resume_summary"] == "Python dev with ML skills"
    assert brief["used_topic_ids"] == ["aiml-overfitting", "aiml-embeddings", "aiml-data-drift"]
    assert brief["seed"] == "stu-1:ai_ml:3"


@patch("app.services.candidate.candidate_brief.db_client")
def test_brief_works_with_no_data(mock_db):
    def mock_table(name):
        t = SimpleNamespace()
        t.select = lambda *a: t
        t.eq = lambda *a, **kw: t
        t.is_ = lambda *a: t
        t.order = lambda *a, **kw: t
        t.limit = lambda *a: t
        t.execute = lambda: SimpleNamespace(data=[])
        return t

    mock_db.table = mock_table

    brief = build_candidate_brief("new-user", "dsa")
    assert brief["resume_summary"] is None
    assert brief["used_topic_ids"] == []
    assert brief["seed"] == "new-user:dsa:0"
