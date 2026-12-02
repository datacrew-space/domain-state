"""The closed union of events an agent yields while running a turn (contract section 2)."""

from __future__ import annotations

from enum import StrEnum
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter


class AgentErrorCode(StrEnum):
    """Named failures a plugin can report. Closed: adding one is a contract change."""

    agent_unavailable = "agent_unavailable"
    conversation_not_found = "conversation_not_found"
    agent_rejected = "agent_rejected"
    tool_loop_exceeded = "tool_loop_exceeded"
    agent_failed = "agent_failed"


class _Event(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ReplyDelta(_Event):
    type: Literal["reply_delta"] = "reply_delta"
    text: str = Field(min_length=1)


class ToolStarted(_Event):
    type: Literal["tool_started"] = "tool_started"
    call_id: str = Field(min_length=1)
    name: str = Field(min_length=1)


class ToolFinished(_Event):
    type: Literal["tool_finished"] = "tool_finished"
    call_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    status: Literal["ok", "error"]


class Done(_Event):
    """Terminal. `conversation_ref` is the value the turn module stores and passes back next turn."""

    type: Literal["done"] = "done"
    conversation_ref: str = Field(min_length=1)


class ErrorEvent(_Event):
    """Terminal."""

    type: Literal["error"] = "error"
    code: AgentErrorCode
    message: str


class Keepalive(_Event):
    type: Literal["keepalive"] = "keepalive"


AgentEvent = Annotated[
    ReplyDelta | ToolStarted | ToolFinished | Done | ErrorEvent | Keepalive,
    Field(discriminator="type"),
]
AGENT_EVENT = TypeAdapter(AgentEvent)

TERMINAL_EVENTS = (Done, ErrorEvent)
