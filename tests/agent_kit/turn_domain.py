"""A small domain for the turn tests: a room with notes (what an agent's tools write), turn runs and a transcript."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Sequence
from typing import Any

from pydantic import Field

from agent_kit.port import ToolCall, ToolDefinition, ToolResult, TurnClaims
from agent_kit.turns import TranscriptItem, TurnRun, register_transcript, register_turn_runs
from domain_state.definition import Domain
from domain_state.errors import DomainError
from domain_state.fields import derived, guarded, immutable
from domain_state.model import Aggregate, Item, Lifecycle, Transition
from domain_state.ops import OpContext
from domain_state.service import DomainService
from domain_state.types import ActorKind, Concurrency, Principal

domain = Domain("chat", roles=["owner", "editor", "agent:author", "system"])

SYSTEM = Principal(actor_id="agent-kit-system", actor_kind=ActorKind.system, role="system")


class Note(Item):
    """A note an agent or a person leaves in the room."""

    lifecycle = Lifecycle(
        initial="draft",
        transitions=[
            Transition("publish", to="published", from_states=["draft"], roles=["owner", "editor"]),
            Transition("retract", to="draft", from_states=["published"]),
        ],
    )

    title: str
    body: str = ""
    status: str = "draft"
    pinned: bool = guarded(False, roles=["owner", "editor"])
    """Only an owner or an editor may pin; the agent role may not."""
    kind: str = immutable("note")
    """Settable when the note is created, never after."""
    word_count: int = derived(0)


class Room(Aggregate):
    title: str
    notes: list[Note] = Field(default_factory=list)
    runs: list[TurnRun] = Field(default_factory=list)
    transcript: list[TranscriptItem] = Field(default_factory=list)


rooms = domain.aggregate(Room, name="room", path="rooms")
register_turn_runs(rooms)
register_transcript(rooms)


@rooms.verb("clear_notes", roles=["owner"], concurrency=Concurrency.commutative)
def clear_notes(draft, args) -> None:
    """Dismiss every note in the room (owner only)."""
    for note in draft.aggregate.notes:
        draft.set_verdict("dismissed", collection="notes", item_id=note.id)


class NotesSurface:
    """The tool layer for tests: one tool, `add_note`, executed as the credential's principal."""

    endpoint = "http://app.test/mcp"

    def __init__(self, service: DomainService) -> None:
        self.service = service
        self.delay = 0.0

    def definitions(self, role: str) -> Sequence[ToolDefinition]:
        return [ToolDefinition(name="add_note", description="Add a note", parameters={"type": "object"})]

    async def execute(self, claims: TurnClaims, call: ToolCall) -> ToolResult:
        if self.delay:
            await asyncio.sleep(self.delay)
        arguments: dict[str, Any] = call.arguments
        try:
            result = await self.service.create_item(
                claims.aggregate_type,
                claims.aggregate_id,
                "notes",
                {"title": arguments["title"]},
                OpContext(principal=claims.principal(), op_id=uuid.uuid4().hex),
            )
        except DomainError as err:
            return ToolResult(content={"error": str(err)}, is_error=True)
        return ToolResult(content={"version": result.version})
