# speech_filter.py
"""Only the interviewer's own words may reach text-to-speech.

livekit-plugins-langchain's LLMAdapter streams the graph in "messages" mode and speaks everything it
receives; it discards the metadata that says which node a message came from. So a tool result such as
"Recorded successfully!" (a ToolMessage from the tool_executor node) was read out to the candidate.

SpeechFilteredGraph wraps the compiled graph and is what the adapter is given. It filters the stream
and forwards everything else untouched, so tool results stay in the graph state for Gemini.

Text that comes in the same model message as a tool call is not spoken either: the model's next message
(after the tool result) is the one the candidate hears, so nothing is said twice. The cost is that each
`llm` message is held until it is complete before its text is passed on.
"""
from typing import Any, AsyncIterator

from langchain_core.messages import AIMessage, BaseMessage

SPEECH_NODE = "llm"


def with_stable_ids(input: Any) -> Any:
    """Give id-less incoming messages an id from their role and position in the incoming list.

    LiveKit's adapter (>= 1.2) already sends its own ids, which are left alone. For callers that send
    none, a replay of the same history then maps onto the same ids (the reducer updates in place), while
    two identical utterances like "yes" and "yes" sit at different positions and stay two messages."""
    if not isinstance(input, dict) or not isinstance(input.get("messages"), list):
        return input
    messages = [
        m if not isinstance(m, BaseMessage) or m.id else m.model_copy(update={"id": f"in-{m.type}-{i}"})
        for i, m in enumerate(input["messages"])
    ]
    return {**input, "messages": messages}


def _has_tool_call(message: AIMessage) -> bool:
    return bool(message.tool_calls or getattr(message, "tool_call_chunks", None))


class SpeechFilteredGraph:
    """Drop-in for the compiled graph, as far as LLMAdapter uses it (astream, aget_state, checkpointer)."""

    def __init__(self, graph: Any) -> None:
        self._graph = graph

    def __getattr__(self, name: str) -> Any:  # checkpointer, aget_state, ... exactly as the graph has them
        return getattr(self._graph, name)

    async def astream(self, input: Any, config: Any = None, **kwargs: Any) -> AsyncIterator[Any]:
        # The adapter asks for "messages" mode; the filter below depends on exactly that item shape
        # (message, metadata), so pin it and do not forward `subgraphs` (it would change the shape).
        kwargs.pop("subgraphs", None)
        kwargs["stream_mode"] = "messages"

        held: list[Any] = []  # items of the llm message being received
        held_id: str | None = None
        held_has_tool_call = False

        async for item in self._graph.astream(with_stable_ids(input), config, **kwargs):
            if not (isinstance(item, tuple) and len(item) == 2):
                continue
            message, metadata = item
            if (metadata or {}).get("langgraph_node") != SPEECH_NODE or not isinstance(message, AIMessage):
                continue  # tool results, other nodes, anything that is not the interviewer talking
            if held and message.id != held_id:  # a new model message has started: the held one is complete
                if not held_has_tool_call:
                    for out in held:
                        yield out
                held, held_has_tool_call = [], False
            held.append(item)
            held_id = message.id
            held_has_tool_call = held_has_tool_call or _has_tool_call(message)

        if held and not held_has_tool_call:
            for out in held:
                yield out
