"""Turn input, transcript entries and the two tool-access shapes (contract section 2)."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator

ACTION_NAME = r"^[a-z][a-z0-9_]*$"


class TurnAction(BaseModel):
    """A typed action: a button press carries one, a typed reply carries text."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(pattern=ACTION_NAME)
    payload: dict[str, Any] = Field(default_factory=dict)


class TurnInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    text: str | None = Field(default=None, min_length=1)
    actions: list[TurnAction] = Field(default_factory=list)

    @model_validator(mode="after")
    def _has_something(self) -> TurnInput:
        if self.text is None and not self.actions:
            raise ValueError("a turn needs text, actions, or both")
        return self


def render_input(turn: TurnInput) -> str:
    """The one renderer a text-only plugin uses for a turn's input: the text, then one line per action."""
    lines = [turn.text] if turn.text else []
    lines += [f"[action {a.name}] {json.dumps(a.payload, sort_keys=True)}" for a in turn.actions]
    return "\n".join(lines)


class TranscriptEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    role: Literal["user", "assistant"]
    text: str


class ToolDefinition(BaseModel):
    """One tool as offered to a model: `parameters` is a JSON Schema object."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(min_length=1)
    description: str = ""
    parameters: dict[str, Any] = Field(default_factory=lambda: {"type": "object", "properties": {}})


class ToolCall(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    call_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    arguments: dict[str, Any] = Field(default_factory=dict)


class ToolResult(BaseModel):
    """What a tool call returns to the model. A refused or failed call is `is_error=True` with the envelope's
    message and hint; an executor never raises for one."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    content: Any
    is_error: bool = False


ToolExecutor = Callable[[ToolCall], Awaitable[ToolResult]]


@dataclass(frozen=True)
class InlineTools:
    """The app runs the tool loop: definitions to offer, and an executor that acts under the turn's credential,
    which the executor holds so the model never sees it. `delegated_token` is the user's session token when the app
    keeps one (`DelegatedTokenSource`), for the agent's own calls to mdrag; it is a secret and never logged."""

    definitions: Sequence[ToolDefinition]
    execute: ToolExecutor
    delegated_token: SecretStr | None = field(default=None, repr=False)
    mode: Literal["inline"] = field(default="inline", init=False)


@dataclass(frozen=True)
class RemoteTools:
    """A harness runs its own tool loop and reaches the app at `endpoint`, presenting `credential`."""

    endpoint: str
    credential: SecretStr
    delegated_token: SecretStr | None = field(default=None, repr=False)
    """The user's session token when the app keeps one: the same token works for mdrag and for the app's API."""
    mode: Literal["remote"] = field(default="remote", init=False)


ToolAccess = InlineTools | RemoteTools
