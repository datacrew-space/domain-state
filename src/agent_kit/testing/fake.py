"""A scripted `Agent`, for the turn module's tests, the plugin contract suite and apps' own tests."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from agent_kit.port import (
    AgentErrorCode,
    AgentEvent,
    ConversationNotFoundError,
    Done,
    ErrorEvent,
    InlineTools,
    RemoteTools,
    ReplyDelta,
    ToolAccess,
    ToolCall,
    ToolFinished,
    ToolResult,
    ToolStarted,
    TranscriptEntry,
    TurnInput,
)


class FakeAgentError(Exception):
    """The script asked for something the agent's tool mode cannot do."""


@dataclass(frozen=True)
class CallTool:
    """Inline mode: ask the executor to run a tool, bracketed by `tool_started` and `tool_finished`."""

    name: str
    arguments: dict[str, Any] = field(default_factory=dict)
    call_id: str = "call-1"


@dataclass(frozen=True)
class Callback:
    """Remote mode: run `fn` with the endpoint and credential, as the harness would use them."""

    fn: Callable[[RemoteTools], Awaitable[None]]


@dataclass(frozen=True)
class Sleep:
    seconds: float


@dataclass(frozen=True)
class Hang:
    """Never produce another event (until cancelled)."""


@dataclass(frozen=True)
class Raise:
    """Raise `error` from the stream, as a buggy plugin would."""

    error: BaseException


Step = AgentEvent | CallTool | Callback | Sleep | Hang | Raise


@dataclass(frozen=True)
class RecordedTurn:
    """What `run_turn` was called with."""

    conversation_ref: str | None
    turn: TurnInput
    transcript: tuple[TranscriptEntry, ...]
    tools: ToolAccess


class FakeAgent:
    """Replays `script` on every turn. `calls` records each turn's arguments, `tool_results` each executor result.
    With `known_refs` set, a conversation ref outside it raises `ConversationNotFoundError`."""

    def __init__(
        self,
        script: Sequence[Step],
        *,
        name: str = "fake",
        stateful: bool = True,
        tool_mode: Literal["inline", "remote"] = "inline",
        known_refs: set[str] | None = None,
    ) -> None:
        self.script = list(script)
        self.name = name
        self.stateful = stateful
        self.tool_mode = tool_mode
        self.known_refs = known_refs
        self.calls: list[RecordedTurn] = []
        self.tool_results: list[ToolResult] = []

    async def run_turn(
        self,
        *,
        conversation_ref: str | None,
        turn: TurnInput,
        tools: ToolAccess,
        transcript: Sequence[TranscriptEntry] = (),
    ) -> AsyncIterator[AgentEvent]:
        self.calls.append(RecordedTurn(conversation_ref, turn, tuple(transcript), tools))
        if conversation_ref is not None and self.known_refs is not None and conversation_ref not in self.known_refs:
            raise ConversationNotFoundError("unknown conversation")
        for step in self.script:
            if isinstance(step, CallTool):
                if not isinstance(tools, InlineTools):
                    raise FakeAgentError("CallTool needs inline tools")
                yield ToolStarted(call_id=step.call_id, name=step.name)
                result = await tools.execute(ToolCall(call_id=step.call_id, name=step.name, arguments=step.arguments))
                self.tool_results.append(result)
                yield ToolFinished(call_id=step.call_id, name=step.name, status="error" if result.is_error else "ok")
            elif isinstance(step, Callback):
                if not isinstance(tools, RemoteTools):
                    raise FakeAgentError("Callback needs remote tools")
                await step.fn(tools)
            elif isinstance(step, Sleep):
                await asyncio.sleep(step.seconds)
            elif isinstance(step, Hang):
                await asyncio.Event().wait()
            elif isinstance(step, Raise):
                raise step.error
            else:
                yield step


def scripted_reply(text: str, ref: str = "conv-1") -> list[Step]:
    """A reply in word-sized deltas, then `Done(ref)`."""
    words = text.split(" ")
    chunks = [words[0], *(f" {word}" for word in words[1:])]
    return [*(ReplyDelta(text=chunk) for chunk in chunks if chunk), Done(conversation_ref=ref)]


@dataclass(frozen=True)
class ToolScenario:
    name: str = "lookup"
    arguments: dict[str, Any] = field(default_factory=lambda: {"query": "x"})


@dataclass
class Scenario:
    """What the plugin's (recorded or fake) backend does for one turn. A plugin factory builds the plugin against a
    backend that behaves like this."""

    reply: str = "Hello from the agent"
    conversation_ref: str = "conv-1"
    tool: ToolScenario | None = None
    """Inline plugins: the backend asks the app to run this tool, then replies."""
    failure: AgentErrorCode | None = None
    """The backend fails in the way this code names, before replying."""
    handed: list[tuple[str, str]] = field(default_factory=list)
    """Remote plugins: the backend appends `(endpoint, credential)` for every tool endpoint it is handed."""


def fake_agent_factory(
    *, stateful: bool = True, tool_mode: Literal["inline", "remote"] = "inline"
) -> Callable[[Scenario], FakeAgent]:
    """The `FakeAgent` as a plugin factory for `make_agent_contract_tests`; it passes the suite in both modes."""

    def build(scenario: Scenario) -> FakeAgent:
        script: list[Step] = []
        if scenario.failure is not None:
            script.append(ErrorEvent(code=scenario.failure, message="the backend failed"))
        else:
            if scenario.tool is not None and tool_mode == "inline":
                script.append(CallTool(scenario.tool.name, scenario.tool.arguments))
            if tool_mode == "remote":

                async def record(tools: RemoteTools) -> None:
                    scenario.handed.append((tools.endpoint, tools.credential.get_secret_value()))

                script.append(Callback(record))
            script += scripted_reply(scenario.reply, scenario.conversation_ref)
        return FakeAgent(script, stateful=stateful, tool_mode=tool_mode, known_refs={scenario.conversation_ref})

    return build


__all__ = [
    "CallTool",
    "Callback",
    "FakeAgent",
    "FakeAgentError",
    "Hang",
    "Raise",
    "RecordedTurn",
    "Scenario",
    "Sleep",
    "Step",
    "ToolScenario",
    "fake_agent_factory",
    "scripted_reply",
]
