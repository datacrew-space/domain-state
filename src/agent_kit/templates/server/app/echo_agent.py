"""An offline agent plugin: answers every turn by repeating the person's message. It needs no model and no
network, so the app can be tried and tested without either, and it is the second choice that proves the agent is
chosen by configuration (`APP_AGENT_PLUGIN=echo`). It is also the smallest example of writing a plugin."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Mapping, Sequence
from typing import Any, ClassVar, Literal

from agent_kit.plugins import AgentConfigError
from agent_kit.port import AgentEvent, Done, ReplyDelta, ToolAccess, TranscriptEntry, TurnInput, render_input


class EchoAgent:
    name: ClassVar[str] = "echo"
    stateful: ClassVar[bool] = False
    tool_mode: ClassVar[Literal["inline", "remote"]] = "inline"

    def __init__(self, prefix: str) -> None:
        self._prefix = prefix

    async def run_turn(
        self,
        *,
        conversation_ref: str | None,
        turn: TurnInput,
        tools: ToolAccess,
        transcript: Sequence[TranscriptEntry] = (),
    ) -> AsyncIterator[AgentEvent]:
        yield ReplyDelta(text=f"{self._prefix}{render_input(turn)}")
        yield Done(conversation_ref=conversation_ref or uuid.uuid4().hex)


def build(settings: Mapping[str, Any]) -> EchoAgent:
    unknown = sorted(set(settings) - {"prefix"})
    if unknown:
        raise AgentConfigError(f"the echo settings do not take {unknown}")
    prefix = settings.get("prefix", "echo: ")
    if not isinstance(prefix, str):
        raise AgentConfigError("the echo setting 'prefix' must be text")
    return EchoAgent(prefix)
