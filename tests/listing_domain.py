"""A test domain shaped like Grill: a listable `session`, and a `draft` kind that stays private to its author
and so is never listable (listing is opt-in per aggregate type)."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from domain_state.definition import Domain
from domain_state.model import Aggregate, Item

domain = Domain("grill", roles=["owner", "editor", "agent:author", "viewer"])


class Turn(Item):
    title: str


class Session(Aggregate):
    title: str
    status: Literal["open", "done"] = "open"
    private_notes: str = ""
    turns: list[Turn] = Field(default_factory=list)


class Draft(Aggregate):
    text: str = ""


class Note(Aggregate):
    body: str = ""


class Report(Aggregate):
    body: str = ""


class SessionRow(BaseModel):
    title: str
    status: str
    turn_count: int


sessions = domain.aggregate(Session, name="session", path="sessions")
drafts = domain.aggregate(Draft, name="draft", path="drafts")
notes = domain.aggregate(Note, name="note", path="notes")

sessions.listable(
    summary=lambda state: SessionRow(title=state["title"], status=state["status"], turn_count=len(state["turns"])),
    summary_model=SessionRow,
)
notes.listable()
# A summary that overflows the 2 KiB cap when the body is long: one such row must not break the whole list.
reports = domain.aggregate(Report, name="report", path="reports")
reports.listable(summary=lambda state: {"body": state["body"]})
