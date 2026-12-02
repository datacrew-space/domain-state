"""The Agent port: one operation, run a turn (contract section 2)."""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from typing import ClassVar, Literal, Protocol, runtime_checkable

from agent_kit.port.events import AgentErrorCode, AgentEvent
from agent_kit.port.models import ToolAccess, TranscriptEntry, TurnInput


class AgentPortError(Exception):
    """A failure a plugin can name. The turn module turns it into an `ErrorEvent` with the same code."""

    code: ClassVar[AgentErrorCode] = AgentErrorCode.agent_failed


class AgentUnavailableError(AgentPortError):
    code = AgentErrorCode.agent_unavailable


class ConversationNotFoundError(AgentPortError):
    code = AgentErrorCode.conversation_not_found


class AgentRejectedError(AgentPortError):
    code = AgentErrorCode.agent_rejected


@runtime_checkable
class Agent(Protocol):
    """A plugin. `stateful` agents keep their own conversation (only the new input is sent); stateless ones get
    the prior transcript. `tool_mode` says which `ToolAccess` shape the plugin consumes.

    `run_turn` yields events and ends with exactly one terminal event (`Done` or `ErrorEvent`). It never logs
    or echoes the credential, the prompt or the reply."""

    name: str
    stateful: bool
    tool_mode: Literal["inline", "remote"]

    def run_turn(
        self,
        *,
        conversation_ref: str | None,
        turn: TurnInput,
        tools: ToolAccess,
        transcript: Sequence[TranscriptEntry] = (),
    ) -> AsyncIterator[AgentEvent]: ...
