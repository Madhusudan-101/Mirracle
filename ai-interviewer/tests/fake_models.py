"""Shared test helpers: a scripted chat model that really streams, and a driver that talks to the
graph through LiveKit's real LLMAdapter. No network, no LiveKit server.

The model is a BaseChatModel with a real `_stream`, so langgraph's messages mode sees genuine
AIMessageChunks (text chunks plus tool-call chunks) - the same shape a streaming Gemini produces.
"""
import json
import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.modules.setdefault("langchain_chroma", types.SimpleNamespace(Chroma=object))

from langchain_core.language_models.chat_models import BaseChatModel  # noqa: E402
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage  # noqa: E402
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult  # noqa: E402
from livekit.agents.llm import ChatContext  # noqa: E402
from livekit.plugins import langchain  # noqa: E402
from pydantic import Field  # noqa: E402

import graph  # noqa: E402
from speech_filter import SpeechFilteredGraph  # noqa: E402

APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def text(content: str) -> AIMessage:
    return AIMessage(content=content)


_ids: list = []


def call(name: str, args: dict, content: str = "", id: str | None = None) -> AIMessage:
    """An assistant message that calls a tool (optionally with spoken text in the same message)."""
    n = len(_ids)
    _ids.append(n)
    return AIMessage(content=content, tool_calls=[{"name": name, "args": args, "id": id or f"call_{n}"}])


class ScriptedChatModel(BaseChatModel):
    """Pops one scripted AIMessage per call and records exactly what it was sent."""

    script: list = Field(default_factory=list)
    calls: list = Field(default_factory=list)  # one list of messages per model call
    tool_call_first: bool = False  # emit the tool-call chunk before the text chunks

    @property
    def _llm_type(self) -> str:
        return "scripted-fake"

    def bind_tools(self, tools, **kwargs):
        return self

    def _next(self, messages) -> AIMessage:
        self.calls.append(list(messages))
        if not self.script:
            raise AssertionError("scripted model ran out of replies")
        return self.script.pop(0)

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        return ChatResult(generations=[ChatGeneration(message=self._next(messages))])

    def _stream(self, messages, stop=None, run_manager=None, **kwargs):
        msg = self._next(messages)
        words = (msg.content or "").split(" ")
        chunks = [AIMessageChunk(content=w + (" " if i < len(words) - 1 else "")) for i, w in enumerate(words) if w]
        tool_chunks = [
            AIMessageChunk(
                content="",
                tool_call_chunks=[{"name": tc["name"], "args": json.dumps(tc["args"]), "id": tc["id"], "index": i}],
            )
            for i, tc in enumerate(msg.tool_calls)
        ]
        for c in (tool_chunks + chunks) if self.tool_call_first else (chunks + tool_chunks):
            yield ChatGenerationChunk(message=c)


def build_workflow(monkeypatch, model: ScriptedChatModel, **kwargs):
    """The real graph, with the Gemini client swapped for `model` and the report upload stubbed."""
    monkeypatch.setattr(graph, "ChatGoogleGenerativeAI", lambda **_: model)
    monkeypatch.setattr(graph.time, "sleep", lambda s: None)
    monkeypatch.setattr(graph, "submit_report", lambda payload: True)
    monkeypatch.chdir(APP_DIR)  # no ./chroma_store here, so no company-info retriever
    kwargs.setdefault("room_name", "room")
    kwargs.setdefault("initial_domain", "dsa")
    workflow, _ = graph.create_workflow(**kwargs)
    return workflow


class Interview:
    """One interview the way production runs it: LiveKit keeps the chat context, the adapter replays
    all of it into the graph on every turn, and whatever the adapter streams is what TTS speaks."""

    THREAD = {"configurable": {"thread_id": "room"}}

    def __init__(self, workflow, model: ScriptedChatModel, raw_graph=False, instructions="You are an interviewer."):
        self.workflow = workflow
        self.model = model
        # Production wiring (agent.py) hands the adapter the filtered graph; raw_graph=True is the old bug.
        self.adapter = langchain.LLMAdapter(
            graph=workflow if raw_graph else SpeechFilteredGraph(workflow), config=self.THREAD
        )
        self.ctx = ChatContext.empty()
        if instructions:  # AgentSession puts the agent instructions into the chat context as a system message
            self.ctx.add_message(role="system", content=instructions)

    async def turn(self, user_text: str | None, replies: list[AIMessage]) -> list[str]:
        """The candidate speaks (None = the agent's opening turn); returns the chunks sent to TTS."""
        if user_text is not None:
            self.ctx.add_message(role="user", content=user_text)
        self.model.script = list(replies)
        spoken: list[str] = []
        async for chunk in self.adapter.chat(chat_ctx=self.ctx):
            if chunk.delta and chunk.delta.content:
                spoken.append(chunk.delta.content)
        if spoken:
            self.ctx.add_message(role="assistant", content="".join(spoken))
        assert not self.model.script, "the graph did not consume every scripted reply"
        return spoken

    async def messages(self) -> list[BaseMessage]:
        return list((await self.workflow.aget_state(self.THREAD)).values["messages"])
