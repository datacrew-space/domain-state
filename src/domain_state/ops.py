"""Operation payloads, the per-request context and the mutation/read result models (R11-R14, R26).

Ops are a closed union discriminated on `op`, so a batch body, a log row and a generated tool schema
all share one definition. None of them carries an actor: attribution comes from `OpContext.principal`.
Item ids may be batch aliases (`$name`) inside a batch; the service resolves them before commit.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr

from domain_state.model import Verdict
from domain_state.types import Principal

_OP_CONFIG = ConfigDict(extra="forbid")


class CreateItem(BaseModel):
    model_config = _OP_CONFIG
    op: Literal["create"] = "create"
    collection: str
    data: dict[str, Any] = Field(default_factory=dict)
    parent_id: str | None = None
    alias: str | None = Field(default=None, pattern=r"^\$[A-Za-z0-9_\-]+$")


class UpdateItem(BaseModel):
    model_config = _OP_CONFIG
    op: Literal["update"] = "update"
    collection: str
    item_id: str
    patch: dict[str, Any]


class SetVerdict(BaseModel):
    model_config = _OP_CONFIG
    op: Literal["set_verdict"] = "set_verdict"
    collection: str
    item_id: str
    verdict: Verdict
    reason: str | None = None


class Move(BaseModel):
    """Reorder within the item's parent: after `after_id`, or before `before_id`; neither = first."""

    model_config = _OP_CONFIG
    op: Literal["move"] = "move"
    collection: str
    item_id: str
    after_id: str | None = None
    before_id: str | None = None


class Reparent(BaseModel):
    model_config = _OP_CONFIG
    op: Literal["reparent"] = "reparent"
    collection: str
    item_id: str
    parent_id: str | None


class UpdateRoot(BaseModel):
    model_config = _OP_CONFIG
    op: Literal["update_root"] = "update_root"
    patch: dict[str, Any]


class TransitionOp(BaseModel):
    """Run a named lifecycle transition on an item (collection+item_id) or on the root (both None).

    `fields` are set in the same primitive op, for fields that must change together with the state
    (R6); they pass the same field-class checks as an update.
    """

    model_config = _OP_CONFIG
    op: Literal["transition"] = "transition"
    name: str
    collection: str | None = None
    item_id: str | None = None
    fields: dict[str, Any] = Field(default_factory=dict)


class DeleteItem(BaseModel):
    model_config = _OP_CONFIG
    op: Literal["delete"] = "delete"
    collection: str
    item_id: str


class CallVerb(BaseModel):
    model_config = _OP_CONFIG
    op: Literal["verb"] = "verb"
    name: str
    collection: str | None = None
    item_id: str | None = None
    args: dict[str, Any] = Field(default_factory=dict)


Op = Annotated[
    CreateItem | UpdateItem | SetVerdict | Move | Reparent | UpdateRoot | TransitionOp | DeleteItem | CallVerb,
    Field(discriminator="op"),
]


class OpContext(BaseModel):
    """Per-request envelope (R13). `op_id` is required on every mutation; the principal is the host's."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    principal: Principal
    op_id: str = Field(min_length=1)
    base_version: int | None = None
    reason: str | None = None
    dry_run: bool = False
    _server_item_ids: frozenset[str] = PrivateAttr(default=frozenset())

    @property
    def server_item_ids(self) -> frozenset[str]:
        """Ids of the items this request writes on the server's behalf (`CreationPolicy`), for guards and item hooks
        that would refuse the same write from the actor. Empty for everything a caller sends. Only the engine sets
        it: it is no constructor argument, so no request can claim it."""
        return self._server_item_ids


class ChangedItem(BaseModel):
    """One item (or the root, when `collection` is None) as it is after the mutation; `item` None = deleted."""

    collection: str | None
    id: str
    item: dict[str, Any] | None


class MutationResult(BaseModel):
    """R14: everything the caller needs without a follow-up read."""

    aggregate_id: str
    version: int
    op_id: str
    changed: list[ChangedItem] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    derived_stale: list[str] = Field(default_factory=list)
    aliases: dict[str, str] = Field(default_factory=dict)
    dry_run: bool = False


class ReadResult(BaseModel):
    aggregate_id: str
    type: str
    version: int
    aggregate: dict[str, Any]


class ItemRead(BaseModel):
    aggregate_id: str
    version: int
    collection: str
    item: dict[str, Any]


class ListRow(BaseModel):
    """One row of a caller's own list: no state and no items, only what the app declared in `listable(summary=...)`."""

    id: str
    kind: str
    created_at: datetime
    updated_at: datetime
    summary: dict[str, Any] | None
    """The app's labels for the row; None when the app's summary hook failed or was over its size cap for it."""


class ListPage(BaseModel):
    """A page of `ListRow`s, newest activity first. `next_cursor` is None on the last page; otherwise send it back as
    `cursor` to continue. It is opaque and good only for the caller and kind it was issued to."""

    items: list[ListRow]
    next_cursor: str | None = None


class ViewResult(BaseModel):
    """A declared derived view (R27) and the aggregate version it was computed from (the view's ETag)."""

    aggregate_id: str
    view: str
    version: int
    value: Any


class OutlineEntry(BaseModel):
    id: str
    collection: str
    title: str | None
    verdict: Verdict
    status: str | None
    parent_id: str | None


class Outline(BaseModel):
    """Small enough to always fit in context (R26): no item bodies."""

    aggregate_id: str
    type: str
    version: int
    status: str | None
    counts: dict[str, int]
    items: list[OutlineEntry]
