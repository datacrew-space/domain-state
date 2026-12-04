"""The domain: the one file a new app is really about. Replace the placeholder aggregate and its items.

The API, the agent's tools and the conformance checks all come from this definition. The shape of a domain
(field classes, lifecycles, guards, verbs) is described in domain-state's `docs/spec.md`.
"""

from __future__ import annotations

from agent_kit.turns import TranscriptItem, TurnRun, register_transcript, register_turn_runs
from domain_state.definition import Domain
from domain_state.fields import guarded
from domain_state.model import Aggregate, Item
from pydantic import Field

# Part of the API surface and the SQLite default; lowercase letters, digits and underscores.
DOMAIN_NAME = "__APP_NAME__"

OWNER = "owner"
AGENT = "agent:author"
VIEWER = "viewer"
SYSTEM = "system"

domain = Domain(DOMAIN_NAME, roles=[OWNER, AGENT, VIEWER, SYSTEM])


class Entry(Item):
    """One thing on the record that the person and the agent both write."""

    title: str
    body: str = ""
    pinned: bool = guarded(False, roles=[OWNER])
    """Only the owner may pin: the agent is never offered this field and a write of it is refused."""


class Record(Aggregate):
    title: str
    entries: list[Entry] = Field(default_factory=list)
    # The two collections the turn module keeps on the aggregate: one run record per turn, and the transcript a
    # stateless model is sent again on every turn. Both are written by the app, never by the agent.
    runs: list[TurnRun] = Field(default_factory=list)
    transcript: list[TranscriptItem] = Field(default_factory=list)


records = domain.aggregate(Record, name="record", path="records")
register_turn_runs(records)
register_transcript(records)
