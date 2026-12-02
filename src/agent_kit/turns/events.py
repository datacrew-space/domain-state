"""What a turn stream carries: the agent's events, bracketed by `turn_started` and `turn_ended` (contract section 4)."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from agent_kit.port import Done, ErrorEvent, Keepalive, ReplyDelta, ToolFinished, ToolStarted


class _TurnFrame(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class TurnStarted(_TurnFrame):
    type: Literal["turn_started"] = "turn_started"
    run_id: str
    conversation_ref: str | None


class TurnEnded(_TurnFrame):
    """Always the last event of a run. `status` is the run record's final status."""

    type: Literal["turn_ended"] = "turn_ended"
    run_id: str
    status: Literal["completed", "failed"]
    error_code: str | None
    conversation_ref: str | None


TurnEvent = Annotated[
    TurnStarted | ReplyDelta | ToolStarted | ToolFinished | Done | ErrorEvent | Keepalive | TurnEnded,
    Field(discriminator="type"),
]


class TurnEnvelope(_TurnFrame):
    """One event of one run, as `TurnRunner.subscribe` delivers it."""

    run_id: str
    event: TurnEvent
