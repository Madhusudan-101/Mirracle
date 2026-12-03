"""Unit tests for topic bank and selection (pure: no model, no network).

Run from ai-interviewer/:  python -m pytest tests/test_topics.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from topics import TOPIC_BANK, TOPICS_PER_SESSION, select_topics  # noqa: E402


def test_every_domain_has_enough_topics():
    for domain, bank in TOPIC_BANK.items():
        assert len(bank) >= TOPICS_PER_SESSION * 2, f"{domain} bank too small"
        ids = [t.id for t in bank]
        assert len(ids) == len(set(ids)), f"{domain} has duplicate IDs"


def test_select_returns_correct_count():
    for domain in TOPIC_BANK:
        topics = select_topics(domain, "user1:ai_ml:0")
        assert len(topics) == TOPICS_PER_SESSION


def test_same_seed_gives_same_topics():
    a = select_topics("ai_ml", "user1:ai_ml:3")
    b = select_topics("ai_ml", "user1:ai_ml:3")
    assert [t.id for t in a] == [t.id for t in b]


def test_different_seeds_give_different_topics():
    a = select_topics("ai_ml", "user1:ai_ml:0")
    b = select_topics("ai_ml", "user1:ai_ml:1")
    assert [t.id for t in a] != [t.id for t in b]


def test_used_topics_are_avoided():
    first = select_topics("web_dev", "u1:web_dev:0")
    used = [t.id for t in first]
    second = select_topics("web_dev", "u1:web_dev:1", used_topic_ids=used)
    overlap = set(t.id for t in second) & set(used)
    assert len(overlap) == 0, f"Repeated topics: {overlap}"


def test_falls_back_when_too_many_used():
    all_ids = [t.id for t in TOPIC_BANK["dsa"]]
    result = select_topics("dsa", "seed", used_topic_ids=all_ids)
    assert len(result) == TOPICS_PER_SESSION


def test_unknown_domain_returns_empty():
    assert select_topics("quantum_computing", "seed") == []
