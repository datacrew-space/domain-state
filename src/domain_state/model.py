"""Base models for aggregates and items (R1-R7).

A domain subclasses `Aggregate` and `Item`. Items live in collections, which are aggregate fields
typed `list[SomeItem]`. System fields on `Item` (id, verdict, position, parent_id, regenerable) are
written only by their dedicated operations, never by `update`; that is why they are `derived` or
`immutable` here.
"""

from __future__ import annotations

import typing
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, ClassVar

from pydantic import BaseModel, ConfigDict

from domain_state.fields import derived, immutable, open_field


class Verdict(StrEnum):
    """Archive state (R11 set_verdict). A dismissed item stays readable, flagged."""

    kept = "kept"
    dismissed = "dismissed"


@dataclass(frozen=True, init=False)
class Transition:
    """A named lifecycle step. Empty `from_states` means from any state; `roles=None` means any writer.

    `sets` names fields this transition may set through its `fields`, whatever their field class (typically
    `derived` fields no `update` may touch, such as a run's `finished_at`): state and payload change together in
    one op (R6), and nothing else can write them. System fields and the lifecycle field cannot be listed."""

    name: str
    to: str
    from_states: tuple[str, ...]
    roles: frozenset[str] | None
    sets: frozenset[str]

    def __init__(
        self,
        name: str,
        to: str,
        from_states: Sequence[str] = (),
        roles: Sequence[str] | None = None,
        sets: Sequence[str] = (),
    ):
        object.__setattr__(self, "name", name)
        object.__setattr__(self, "to", to)
        object.__setattr__(self, "from_states", tuple(from_states))
        object.__setattr__(self, "roles", frozenset(roles) if roles is not None else None)
        object.__setattr__(self, "sets", frozenset(sets))


@dataclass(frozen=True, init=False)
class Lifecycle:
    """A state machine on one field (R6). The field only ever changes through a named transition."""

    initial: str
    transitions: tuple[Transition, ...]
    field: str
    states: frozenset[str]

    def __init__(self, *, initial: str, transitions: Sequence[Transition], field: str = "status"):
        states = {initial}
        for t in transitions:
            states.add(t.to)
            states.update(t.from_states)
        names = [t.name for t in transitions]
        if len(names) != len(set(names)):
            raise ValueError("transition names must be unique")
        object.__setattr__(self, "initial", initial)
        object.__setattr__(self, "transitions", tuple(transitions))
        object.__setattr__(self, "field", field)
        object.__setattr__(self, "states", frozenset(states))

    def get(self, name: str) -> Transition | None:
        return next((t for t in self.transitions if t.name == name), None)


class Item(BaseModel):
    """Base for every item kind. Class-level settings are `ClassVar`s so they never become fields."""

    model_config = ConfigDict(extra="forbid")

    lifecycle: ClassVar[Lifecycle | None] = None
    parent_collection: ClassVar[str | None] = None
    """Collection that `parent_id` points into; None means this kind does not nest (R2)."""
    title_field: ClassVar[str | None] = "title"
    """Field shown as the title in the outline read."""

    id: str = immutable("")
    schema_version: int = derived(1)
    verdict: Verdict = derived(Verdict.kept)
    verdict_reason: str | None = derived(None)
    position: str = derived("")
    parent_id: str | None = derived(None)
    derived_from: list[str] = open_field(default_factory=list)
    regenerable: bool = derived(False)
    regenerable_reason: str | None = derived(None)


ITEM_SYSTEM_FIELDS: dict[str, str] = {
    "id": "Ids are server-minted and immutable.",
    "schema_version": "schema_version is maintained by the server.",
    "verdict": "Use set_verdict to keep or dismiss an item.",
    "verdict_reason": "Use set_verdict with a reason.",
    "position": "Use move with after_id or before_id to reorder.",
    "parent_id": "Use reparent to move an item to another parent.",
    "regenerable": "regenerable is set by the server when a source item changes.",
    "regenerable_reason": "regenerable_reason is set by the server.",
}


class Aggregate(BaseModel):
    """Base for every aggregate type: the unit of versioning, locking, history and authorization (R1)."""

    model_config = ConfigDict(extra="forbid")

    lifecycle: ClassVar[Lifecycle | None] = None

    id: str = immutable("")
    scope_id: str | None = immutable(None)
    schema_version: int = derived(1)

    @classmethod
    def upcast(cls, data: dict[str, Any]) -> dict[str, Any]:
        """Override to migrate stored data written under an older `schema_version` (R7). Runs on every load."""
        return data


AGGREGATE_SYSTEM_FIELDS: dict[str, str] = {
    "id": "Ids are server-minted and immutable.",
    "scope_id": "scope_id is fixed when the aggregate is created.",
    "schema_version": "schema_version is maintained by the server.",
}


def collections_of(aggregate_cls: type[Aggregate]) -> dict[str, type[Item]]:
    """The item collections of an aggregate type: every field annotated `list[<Item subclass>]`."""
    found: dict[str, type[Item]] = {}
    for name, info in aggregate_cls.model_fields.items():
        annotation = info.annotation
        if typing.get_origin(annotation) is list:
            (arg,) = typing.get_args(annotation)
            if isinstance(arg, type) and issubclass(arg, Item):
                found[name] = arg
    return found


def root_field_names(aggregate_cls: type[Aggregate]) -> list[str]:
    collections = collections_of(aggregate_cls)
    return [n for n in aggregate_cls.model_fields if n not in collections]
