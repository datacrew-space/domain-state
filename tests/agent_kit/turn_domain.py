"""A small domain for the turn tests: a room with notes (what an agent's tools write), turn runs and a transcript."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Sequence
from typing import Any

from pydantic import Field, SecretStr

from agent_kit.port import ToolCall, ToolDefinition, ToolResult, TurnCredentials
from agent_kit.turns import TranscriptItem, TurnRun, register_transcript, register_turn_runs
from domain_state.definition import Domain
from domain_state.errors import DomainError
from domain_state.model import Aggregate, Item
from domain_state.ops import OpContext
from domain_state.service import DomainService
from domain_state.types import ActorKind, Principal

domain = Domain("chat", roles=["owner", "editor", "agent:author", "system"])

SYSTEM = Principal(actor_id="agent-kit-system", actor_kind=ActorKind.system, role="system")


class Note(Item):
    title: str


class Room(Aggregate):
    title: str
    notes: list[Note] = Field(default_factory=list)
    runs: list[TurnRun] = Field(default_factory=list)
    transcript: list[TranscriptItem] = Field(default_factory=list)


rooms = domain.aggregate(Room, name="room", path="rooms")
register_turn_runs(rooms)
register_transcript(rooms)


class NotesSurface:
    """The tool layer for tests: one tool, `add_note`, executed as the credential's principal."""

    endpoint = "http://app.test/mcp"

    def __init__(self, service: DomainService, credentials: TurnCredentials) -> None:
        self.service = service
        self.credentials = credentials
        self.tokens_seen: list[str] = []
        self.delay = 0.0

    def definitions(self, role: str) -> Sequence[ToolDefinition]:
        return [ToolDefinition(name="add_note", description="Add a note", parameters={"type": "object"})]

    async def execute(self, credential: SecretStr, call: ToolCall) -> ToolResult:

        self.tokens_seen.append(credential.get_secret_value())
        if self.delay:
            await asyncio.sleep(self.delay)
        claims = await self.credentials.verify(credential)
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
