"""Bug 2: tool results ("Recorded successfully!") were spoken to the candidate.

LLMAdapter turns every message it streams into speech and ignores which node it came from.
SpeechFilteredGraph sits between the adapter and the graph so only the interviewer's own words
(the "llm" node) can reach TTS. These tests use the real adapter and the real graph (fake model).

Run from ai-interviewer/:  python -m pytest tests
"""
import asyncio

import pytest
from fake_models import Interview, ScriptedChatModel, build_workflow, call, text

from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage, SystemMessage, ToolMessage

from speech_filter import SpeechFilteredGraph


def spoken_text(chunks) -> str:
    return "".join(chunks)


def run_turn(monkeypatch, replies, user="I think it is a hash map", filtered=True, model=None, **kw):
    """One candidate turn through LLMAdapter. Returns (spoken text, chunk list, stored messages)."""
    model = model or ScriptedChatModel()

    async def main():
        workflow = build_workflow(monkeypatch, model, **kw)
        interview = Interview(workflow, model, raw_graph=not filtered)
        chunks = await interview.turn(user, replies)
        return chunks, await interview.messages()

    chunks, stored = asyncio.run(main())
    return spoken_text(chunks), chunks, stored


RECORD = call("record_answer_tool", {"question": "q", "answer": "a"})


# ── the bug, and the fix ────────────────────────────────────────────

def test_without_the_filter_the_tool_result_is_spoken(monkeypatch):
    """Documents the cause: this is what LLMAdapter does with the raw graph."""
    spoken, _, _ = run_turn(monkeypatch, [RECORD, text("Next question")], filtered=False)
    assert "Recorded successfully!" in spoken


def test_record_answer_result_is_never_spoken_but_the_next_question_is(monkeypatch):
    spoken, _, stored = run_turn(monkeypatch, [RECORD, text("Nice one. Next, tell me about hashing.")])
    assert "Recorded" not in spoken
    assert spoken == "Nice one. Next, tell me about hashing."  # same-turn follow-up question still happens
    # ...but Gemini still gets the tool result: it stays in the graph state.
    assert any(isinstance(m, ToolMessage) and m.content == "Recorded successfully!" for m in stored)


def test_select_domain_results_are_never_spoken(monkeypatch):
    spoken, _, stored = run_turn(
        monkeypatch,
        [call("select_domain_tool", {"domain": "web development"}), text("Great, web development it is.")],
        initial_domain=None,
    )
    assert spoken == "Great, web development it is."
    assert any(isinstance(m, ToolMessage) and m.content == "Domain set to Web Development." for m in stored)


def test_unrecognised_domain_and_company_info_results_are_never_spoken(monkeypatch):
    spoken, _, stored = run_turn(
        monkeypatch,
        [call("select_domain_tool", {"domain": "astrology"}), text("Which of the three domains?")],
        initial_domain=None,
    )
    assert spoken == "Which of the three domains?"
    assert any(isinstance(m, ToolMessage) and "Could not recognize" in m.content for m in stored)

    spoken, _, stored = run_turn(
        monkeypatch, [call("company_info_tool", {"query": "mission"}), text("I don't have those details.")]
    )
    assert spoken == "I don't have those details."
    assert any(isinstance(m, ToolMessage) and m.content == "No company information is available." for m in stored)


def test_assistant_text_still_streams_in_pieces(monkeypatch):
    spoken, chunks, _ = run_turn(monkeypatch, [text("Walk me through how a hash map handles collisions.")])
    assert spoken == "Walk me through how a hash map handles collisions."
    assert len(chunks) > 1  # delivered as the model's own chunks, not collapsed into one blob


# ── text spoken in the same message as a tool call ──────────────────

@pytest.mark.parametrize("tool_call_first", [False, True])
def test_text_in_the_same_message_as_a_tool_call_is_not_spoken_twice(monkeypatch, tool_call_first):
    model = ScriptedChatModel(tool_call_first=tool_call_first)
    reply_with_call = call("record_answer_tool", {"question": "q", "answer": "a"}, content="Got it, let's move on.")
    spoken, _, stored = run_turn(
        monkeypatch, [reply_with_call, text("Got it, let's move on. Tell me about hashing.")], model=model
    )
    assert spoken == "Got it, let's move on. Tell me about hashing."  # one copy, not a half sentence plus a repeat
    # The model still sees its own earlier words in the history.
    assert any(isinstance(m, AIMessage) and m.tool_calls and m.content == "Got it, let's move on." for m in stored)


# ── the wrapper in isolation ────────────────────────────────────────

class FakeGraph:
    checkpointer = object()

    def __init__(self, items):
        self.items, self.seen = items, []

    async def astream(self, input, config=None, **kwargs):
        self.seen.append((input, config, kwargs))
        for it in self.items:
            yield it

    async def aget_state(self, config):
        return ("state", config)


def stream_through(items, input=None, **kw):
    fake = FakeGraph(items)

    async def main():
        return [it async for it in SpeechFilteredGraph(fake).astream(input or {"messages": []}, {"a": 1}, **kw)]

    return asyncio.run(main()), fake


LLM = {"langgraph_node": "llm"}


def test_only_llm_node_assistant_messages_pass():
    items = [
        (ToolMessage(content="Recorded successfully!", tool_call_id="1"), {"langgraph_node": "tool_executor"}),
        (ToolMessage(content="leaked", tool_call_id="1"), LLM),  # a ToolMessage is dropped even from "llm"
        (AIMessage(content="from another node"), {"langgraph_node": "other"}),
        (AIMessage(content="Thank you for your time!", id="m1"), LLM),  # e.g. the farewell: a whole message
    ]
    out, _ = stream_through(items)
    assert [m.content for m, _ in out] == ["Thank you for your time!"]


def test_chunks_of_a_message_with_tool_calls_are_dropped_and_others_kept():
    items = [
        (AIMessageChunk(content="Okay, ", id="a"), LLM),
        (AIMessageChunk(content="moving on.", id="a"), LLM),
        (AIMessageChunk(content="", id="a", tool_call_chunks=[{"name": "t", "args": "{}", "id": "1", "index": 0}]), LLM),
        (AIMessageChunk(content="What is ", id="b"), LLM),
        (AIMessageChunk(content="a heap?", id="b"), LLM),
    ]
    out, _ = stream_through(items)
    assert "".join(m.content for m, _ in out) == "What is a heap?"


def test_forwards_the_things_the_adapter_relies_on():
    fake = FakeGraph([])
    wrapped = SpeechFilteredGraph(fake)
    assert wrapped.checkpointer is fake.checkpointer  # adapter only de-duplicates replies when this is truthy
    assert asyncio.run(wrapped.aget_state({"k": 1})) == ("state", {"k": 1})
    _, fake = stream_through([], context="ctx", subgraphs=True, stream_mode=["messages", "custom"])
    kwargs = fake.seen[0][2]
    assert kwargs["context"] == "ctx" and kwargs["stream_mode"] == "messages" and "subgraphs" not in kwargs


def test_messages_without_ids_get_stable_distinct_ids_so_replays_dedupe_and_repeats_survive():
    history = lambda: {"messages": [  # noqa: E731
        SystemMessage(content="be nice"), HumanMessage(content="yes"), AIMessage(content="ok?"), HumanMessage(content="yes")]}
    _, first = stream_through([], input=history())
    _, replay = stream_through([], input=history())
    ids = [m.id for m in first.seen[0][0]["messages"]]
    assert ids == [m.id for m in replay.seen[0][0]["messages"]]  # same history -> same ids (idempotent)
    assert len(set(ids)) == 4 and all(ids)  # the two identical "yes" messages stay distinct
    # Ids the adapter already supplies are never touched.
    _, kept = stream_through([], input={"messages": [HumanMessage(content="x", id="lk_1")]})
    assert kept.seen[0][0]["messages"][0].id == "lk_1"
