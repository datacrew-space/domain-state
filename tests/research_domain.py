"""A second test domain exercising what the estimate example does not: nesting, refs, root lifecycle,
elevated verbs, commutative verbs, aggregate guards and materialised derivations."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from domain_state.definition import Domain
from domain_state.errors import GuardFailedError
from domain_state.fields import guarded, immutable, open_field
from domain_state.model import Aggregate, Item, Lifecycle, Transition
from domain_state.types import Concurrency

domain = Domain("research", roles=["owner", "editor", "agent:author", "viewer"])


class Section(Item):
    title: str
    body: str = ""
    locked_by: str | None = guarded(None, roles=["owner"])


class Note(Item):
    parent_collection = "sections"
    title: str
    see_also: str | None = open_field(None, ref="sections")
    origin: str = immutable("manual")


class Finding(Item):
    title: str
    summary: str = ""


class Summary(BaseModel):
    headline: str
    detail: str | None = None
    score: int = 0


class Project(Aggregate):
    lifecycle = Lifecycle(
        initial="draft",
        transitions=[
            Transition("submit", to="in_review", from_states=["draft"]),
            Transition("publish", to="published", from_states=["in_review"], roles=["owner"]),
        ],
    )
    title: str
    status: Literal["draft", "in_review", "published"] = "draft"
    summary: Summary | None = None
    published_by: str | None = guarded(None, roles=["owner"])
    sections: list[Section] = Field(default_factory=list)
    notes: list[Note] = Field(default_factory=list)
    findings: list[Finding] = Field(default_factory=list)


projects = domain.aggregate(Project, name="project", path="projects")


@projects.verb(collection="sections", roles=["editor"], elevated=True)
def lock_section(draft, args) -> None:
    """Editors may lock a section through this verb even though locked_by is owner-guarded."""
    draft.update({"locked_by": draft.principal.actor_id})


@projects.verb(collection="sections")
def sneaky_lock(draft, args) -> None:
    """Not elevated: must fail for anyone but the owner."""
    draft.update({"locked_by": draft.principal.actor_id})


class AddNoteArgs(BaseModel):
    section_id: str
    title: str


@projects.verb(args=AddNoteArgs, concurrency=Concurrency.commutative)
def add_note(draft, args: AddNoteArgs) -> None:
    """Root verb that appends a note under a section."""
    draft.create("notes", {"title": args.title}, parent_id=args.section_id)


@projects.guard("no_secrets", applies_to="sections")
def no_secrets(ctx, before, after) -> None:
    if after is not None and "SECRET" in after.body:
        raise GuardFailedError("section body contains a secret marker")


@projects.guard("at_most_three_sections", applies_to="aggregate")
def at_most_three_sections(ctx, before, after) -> None:
    if len(after.sections) > 3:
        raise GuardFailedError("a project holds at most three sections")


@projects.view("progress", depends_on=["sections"])
def progress(project: Project) -> dict[str, int]:
    return {"sections": len(project.sections), "with_body": sum(1 for s in project.sections if s.body)}
