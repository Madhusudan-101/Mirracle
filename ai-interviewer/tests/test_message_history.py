"""Bug 1: the graph stored the whole LiveKit chat history again on every turn.

LLMAdapter replays the full chat context into the graph each turn; the graph's checkpointer
already holds the earlier messages. These tests drive the real adapter against the real graph
(fake model, no network) and check that nothing is stored twice and nothing real is lost.

Run from ai-interviewer/:  python -m pytest tests
"""
import asyncio
import logging

from fake_models import Interview, ScriptedChatModel, build_workflow, call, text

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

import graph

TURNS = 15
TOOL_TURN = 5  # on this turn the model records the answer, then asks the next question
REPEATED = {4, 8, 12}  # the candidate just says "yes"


def user_line(turn: int) -> str:
    return "yes" if turn in REPEATED else f"answer {turn}"


async def run_interview(monkeypatch, turns=TURNS):
    model = ScriptedChatModel()
    interview = Interview(build_workflow(monkeypatch, model), model)
    counts = []
    for t in range(1, turns + 1):
        if t == TOOL_TURN:
            replies = [
                call("record_answer_tool", {"question": "q", "answer": "a"}, content="Let me note that."),
                text(f"Next question {t}"),
            ]
        else:
            replies = [text(f"Reply {t}")]
        await interview.turn(user_line(t), replies)
        counts.append(len(await interview.messages()))
    return interview, model, counts


def test_stored_history_grows_linearly_over_15_turns(monkeypatch):
    _, _, counts = asyncio.run(run_interview(monkeypatch))
    # system prompt (1) + per turn: the candidate's message and the interviewer's reply (2);
    # the tool turn adds the tool-call message and its ToolMessage (2 more).
    expected = [1 + 2 * t + (2 if t >= TOOL_TURN else 0) for t in range(1, TURNS + 1)]
    assert counts == expected
    assert counts[12] == 29  # turn 13; the buggy reducer stored 114 here


def test_replaying_the_same_history_is_idempotent(monkeypatch):
    async def main():
        interview, _, _ = await run_interview(monkeypatch, turns=6)
        before = await interview.messages()
        # The adapter's own replay of the unchanged chat context, three more times.
        for _ in range(3):
            incoming = [
                {"system": SystemMessage, "user": HumanMessage}[m.role](content=m.raw_text_content, id=m.id)
                for m in interview.ctx.messages()
                if m.role in ("system", "user")
            ]
            await interview.workflow.aupdate_state(interview.THREAD, {"messages": incoming})
        return before, await interview.messages()

    before, after = asyncio.run(main())
    assert [m.id for m in after] == [m.id for m in before]
    assert len(after) == len(before)


def test_tool_call_and_tool_response_stay_paired_for_the_model(monkeypatch):
    async def main():
        interview, model, _ = await run_interview(monkeypatch)
        return await interview.messages(), model.calls

    stored, calls = asyncio.run(main())

    i = next(i for i, m in enumerate(stored) if isinstance(m, AIMessage) and m.tool_calls)
    assert isinstance(stored[i + 1], ToolMessage)
    assert stored[i + 1].tool_call_id == stored[i].tool_calls[0]["id"]
    assert stored[i + 1].content == "Recorded successfully!"

    # Every prompt Gemini would have received: each tool response directly follows its call.
    assert any(isinstance(m, ToolMessage) for prompt in calls for m in prompt)
    for prompt in calls:
        for j, m in enumerate(prompt):
            if isinstance(m, ToolMessage):
                prev = prompt[j - 1]
                assert isinstance(prev, AIMessage) and m.tool_call_id in {tc["id"] for tc in prev.tool_calls}


def test_repeated_identical_user_utterances_are_all_kept(monkeypatch):
    stored = asyncio.run(_stored(monkeypatch))
    humans = [m.content for m in stored if isinstance(m, HumanMessage)]
    assert humans.count("yes") == len(REPEATED)
    assert humans == [user_line(t) for t in range(1, TURNS + 1)]  # all of them, in order


def test_every_reply_is_stored_once_and_in_order(monkeypatch):
    stored = asyncio.run(_stored(monkeypatch))
    replies = [m.content for m in stored if isinstance(m, AIMessage) and m.content and not m.tool_calls]
    assert replies == [f"Next question {t}" if t == TOOL_TURN else f"Reply {t}" for t in range(1, TURNS + 1)]


async def _stored(monkeypatch):
    interview, _, _ = await run_interview(monkeypatch)
    return await interview.messages()


# ── safety cap in call_llm ──────────────────────────────────────────

def _long_history(pairs: int) -> list:
    """pairs of (user, assistant) turns with unique ids, and a tool-call/response pair every 7th turn."""
    msgs = []
    for i in range(pairs):
        msgs.append(HumanMessage(content=f"u{i}", id=f"h{i}"))
        if i % 7 == 3:
            msgs.append(AIMessage(content="", id=f"c{i}", tool_calls=[{"name": "record_answer_tool", "args": {}, "id": f"t{i}"}]))
            msgs.append(ToolMessage(content="Recorded successfully!", tool_call_id=f"t{i}", id=f"r{i}"))
        msgs.append(AIMessage(content=f"a{i}", id=f"a{i}"))
    return msgs


def test_call_llm_caps_a_runaway_history_without_splitting_tool_pairs(monkeypatch, caplog):
    model = ScriptedChatModel()
    workflow = build_workflow(monkeypatch, model)
    history = _long_history(60)  # well over the cap
    assert len(history) > graph.MAX_HISTORY_MESSAGES + 10
    model.script = [text("ok")]
    with caplog.at_level(logging.INFO, logger=graph.logger.name):
        asyncio.run(workflow.ainvoke({"messages": history}, config=Interview.THREAD))

    sent = model.calls[0]
    assert isinstance(sent[0], SystemMessage)
    body = sent[1:]
    assert len(body) <= graph.MAX_HISTORY_MESSAGES
    assert isinstance(body[0], HumanMessage), "the kept window starts on a user turn, never mid tool-pair"
    assert body[-1].content == "a59"  # the most recent messages are kept
    for j, m in enumerate(body):
        if isinstance(m, ToolMessage):
            assert isinstance(body[j - 1], AIMessage) and body[j - 1].tool_calls
    assert any(f"{len(history)} messages" in r.getMessage() for r in caplog.records)


def test_call_llm_leaves_a_normal_history_alone_and_logs_the_count(monkeypatch, caplog):
    model = ScriptedChatModel()
    workflow = build_workflow(monkeypatch, model)
    model.script = [text("ok")]
    with caplog.at_level(logging.INFO, logger=graph.logger.name):
        asyncio.run(workflow.ainvoke({"messages": [HumanMessage(content="hi", id="h0")]}, config=Interview.THREAD))
    assert len(model.calls[0]) == 2  # system prompt + the one message
    assert any("1 messages" in r.getMessage() for r in caplog.records)
