# transcript.py
"""The real conversation, captured from the voice session - not written by the interviewer LLM.

TranscriptRecorder listens to the LiveKit AgentSession's `conversation_item_added` event, which fires
once for every *committed* message: the candidate's final transcript (never interim speech) and what the
interviewer actually said. Turns are kept in memory in order, and sent to the backend in small batches
(every FLUSH_EVERY turns, and once more on shutdown) so a crash does not lose the whole interview. Sending
is idempotent: the backend upserts by (room_id, turn_index), so a retry or a resend is harmless.

Nothing here logs what was said.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

MAX_TURN_CHARS = 4000        # one turn is cut here (a monologue, or an STT runaway)
MAX_TURNS = 300              # the whole interview stops being recorded here
MAX_TOTAL_CHARS = 150_000    # ...or here, whichever comes first (keeps the grading prompt bounded)
FLUSH_EVERY = 5
TRUNCATION_MARK = " [cut]"

_SPEAKERS = {"user": "candidate", "assistant": "interviewer"}


class TranscriptRecorder:
    def __init__(self, send: Optional[Callable[[List[Dict[str, Any]]], bool]] = None) -> None:
        # `send` takes a batch of turns and returns True when the backend accepted it (blocking call).
        self._send = send
        self.turns: List[Dict[str, Any]] = []
        self.truncated = False
        self._sent = 0                      # turns[:_sent] have reached the backend
        self._total_chars = 0
        self._lock = asyncio.Lock()

    # ── capture ─────────────────────────────────────────────────
    def add(self, speaker: str, text: Optional[str], at: Optional[float] = None) -> bool:
        """Record one final turn. Returns False when it was skipped (empty, or over a limit)."""
        text = " ".join((text or "").split())      # collapse whitespace; empty stays empty
        if not text or speaker not in ("candidate", "interviewer"):
            return False
        if len(self.turns) >= MAX_TURNS or self._total_chars >= MAX_TOTAL_CHARS:
            self.truncated = True
            return False
        if len(text) > MAX_TURN_CHARS:
            text = text[: MAX_TURN_CHARS - len(TRUNCATION_MARK)] + TRUNCATION_MARK
            self.truncated = True
        self._total_chars += len(text)
        moment = datetime.fromtimestamp(at, timezone.utc) if at else datetime.now(timezone.utc)
        self.turns.append({
            "turn_index": len(self.turns), "speaker": speaker, "text": text, "spoken_at": moment.isoformat(),
        })
        return True

    def on_item_added(self, event: Any) -> None:
        """Handler for AgentSession's `conversation_item_added` event."""
        item = getattr(event, "item", None)
        speaker = _SPEAKERS.get(getattr(item, "role", None))
        if speaker is None:                         # system messages, handoffs, anything that is not speech
            return
        text = getattr(item, "text_content", None)
        if self.add(speaker, text, getattr(item, "created_at", None)):
            self._maybe_flush()

    def attach(self, session: Any) -> None:
        session.on("conversation_item_added", self.on_item_added)

    # ── read ────────────────────────────────────────────────────
    def snapshot(self) -> List[Dict[str, Any]]:
        return [dict(t) for t in self.turns]

    # ── send ────────────────────────────────────────────────────
    def _maybe_flush(self) -> None:
        if self._send is None or len(self.turns) - self._sent < FLUSH_EVERY:
            return
        try:
            asyncio.get_running_loop().create_task(self.flush())
        except RuntimeError:                        # no loop (called from sync code): the final flush covers it
            pass

    async def flush(self) -> bool:
        """Send every turn not yet sent. On failure they stay queued for the next flush."""
        if self._send is None:
            return True
        async with self._lock:
            pending_to = len(self.turns)
            batch = self.snapshot()[self._sent:pending_to]
            if not batch:
                return True
            ok = False
            try:
                ok = bool(await asyncio.to_thread(self._send, batch))
            except Exception:  # noqa: BLE001 - never let a send failure touch the interview
                ok = False
            if ok:
                self._sent = pending_to
            return ok
