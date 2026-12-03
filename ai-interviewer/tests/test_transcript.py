"""Capturing the real conversation from the voice session (no network, no LiveKit server).

Run from ai-interviewer/:  python -m pytest tests
"""
import asyncio
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from livekit.agents.llm import ChatMessage  # noqa: E402
from livekit.agents.voice.events import ConversationItemAddedEvent  # noqa: E402

import transcript  # noqa: E402
from transcript import TranscriptRecorder  # noqa: E402


def event(role, text, at=1_700_000_000.0):
    """A conversation_item_added event as the installed livekit-agents builds it."""
    return ConversationItemAddedEvent(item=ChatMessage(role=role, content=[text], created_at=at))


def fake(role, text, at=None):
    return SimpleNamespace(item=SimpleNamespace(role=role, text_content=text, created_at=at))


def test_turns_are_recorded_in_order_with_speaker_text_and_time():
    rec = TranscriptRecorder()
    rec.on_item_added(event("assistant", "Tell me about yourself.", 1_700_000_000.0))
    rec.on_item_added(event("user", "I build APIs.", 1_700_000_005.5))
    rec.on_item_added(event("assistant", "How do you shard?", 1_700_000_009.0))
    assert [(t["turn_index"], t["speaker"], t["text"]) for t in rec.turns] == [
        (0, "interviewer", "Tell me about yourself."), (1, "candidate", "I build APIs."),
        (2, "interviewer", "How do you shard?")]
    assert rec.turns[1]["spoken_at"].startswith("2023-11-14T22:13:25")      # from the event's own timestamp


def test_only_speech_is_recorded_and_empty_text_is_skipped():
    rec = TranscriptRecorder()
    for ev in (fake("system", "You are an interviewer."), fake("developer", "x"), fake(None, "x"),
               fake("user", ""), fake("user", "   \n "), fake("user", None), SimpleNamespace(item=None),
               fake("user", "real answer")):
        rec.on_item_added(ev)
    assert [t["text"] for t in rec.turns] == ["real answer"] and rec.turns[0]["turn_index"] == 0


def test_whitespace_is_collapsed():
    rec = TranscriptRecorder()
    rec.on_item_added(fake("user", "  a   lot\n of   space "))
    assert rec.turns[0]["text"] == "a lot of space"


def test_only_final_committed_items_are_listened_to_never_interim_transcripts():
    registered = []
    session = SimpleNamespace(on=lambda name, handler=None: registered.append(name))
    TranscriptRecorder().attach(session)
    assert registered == ["conversation_item_added"]       # not user_input_transcribed (interim + final segments)


def test_one_long_turn_is_cut_and_noted():
    rec = TranscriptRecorder()
    rec.on_item_added(fake("user", "word " * 2000))        # 10,000 characters
    t = rec.turns[0]["text"]
    assert len(t) <= transcript.MAX_TURN_CHARS and t.endswith(transcript.TRUNCATION_MARK) and rec.truncated


def test_the_whole_interview_stops_at_the_turn_limit_and_says_so():
    rec = TranscriptRecorder()
    for i in range(transcript.MAX_TURNS + 20):
        rec.on_item_added(fake("user" if i % 2 else "assistant", f"turn {i}"))
    assert len(rec.turns) == transcript.MAX_TURNS and rec.truncated
    assert rec.turns[-1]["turn_index"] == transcript.MAX_TURNS - 1


def test_the_whole_interview_stops_at_the_character_limit(monkeypatch):
    monkeypatch.setattr(transcript, "MAX_TOTAL_CHARS", 100)
    rec = TranscriptRecorder()
    for _ in range(10):
        rec.on_item_added(fake("user", "x" * 60))
    assert len(rec.turns) == 2 and rec.truncated


def test_a_short_interview_is_not_marked_truncated():
    rec = TranscriptRecorder()
    rec.on_item_added(fake("user", "hello"))
    assert not rec.truncated


def test_snapshot_is_a_copy():
    rec = TranscriptRecorder()
    rec.on_item_added(fake("user", "hello"))
    rec.snapshot()[0]["text"] = "tampered"
    assert rec.turns[0]["text"] == "hello"


# ── sending ─────────────────────────────────────────────────────────

def make(ok=True):
    calls = []

    def send(batch):
        calls.append([t["turn_index"] for t in batch])
        return ok() if callable(ok) else ok

    return TranscriptRecorder(send=send), calls


def test_a_batch_is_sent_automatically_every_few_turns():
    async def main():
        rec, calls = make()
        for i in range(transcript.FLUSH_EVERY):
            rec.on_item_added(fake("user", f"t{i}"))
        await asyncio.sleep(0.05)                           # let the background send run
        return calls

    assert asyncio.run(main()) == [list(range(transcript.FLUSH_EVERY))]


def test_flush_sends_each_turn_once_and_is_idempotent():
    async def main():
        rec, calls = make()
        for i in range(3):
            rec.on_item_added(fake("user", f"t{i}"))
        assert await rec.flush() and await rec.flush()      # the second finds nothing new
        rec.on_item_added(fake("user", "t3"))
        await rec.flush()
        return calls

    assert asyncio.run(main()) == [[0, 1, 2], [3]]


def test_a_failed_send_keeps_the_turns_queued_and_resends_the_same_indexes():
    async def main():
        results = iter([False, True])
        rec, calls = make(ok=lambda: next(results))
        for i in range(3):
            rec.on_item_added(fake("user", f"t{i}"))
        first = await rec.flush()
        second = await rec.flush()
        return first, second, calls

    assert asyncio.run(main()) == (False, True, [[0, 1, 2], [0, 1, 2]])   # same indexes: the backend upserts


def test_a_send_that_raises_never_breaks_the_interview():
    async def main():
        def boom(batch):
            raise RuntimeError("backend down")
        rec = TranscriptRecorder(send=boom)
        rec.on_item_added(fake("user", "hello"))
        return await rec.flush(), len(rec.turns)

    assert asyncio.run(main()) == (False, 1)


def test_without_a_sender_everything_still_works_in_memory():
    async def main():
        rec = TranscriptRecorder()
        rec.on_item_added(fake("user", "hello"))
        return await rec.flush()

    assert asyncio.run(main()) is True


def test_nothing_is_printed_while_recording(capsys):
    rec = TranscriptRecorder()
    rec.on_item_added(fake("user", "my secret answer"))
    out = capsys.readouterr()
    assert "secret" not in out.out + out.err
