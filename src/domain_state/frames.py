"""Frames: the append-only op log and the change feed are one closed union (R18, R20, design D7).

Every frame carries the aggregate version after it, its op_id, the actor (from the Principal only),
and whole snapshots: `after` is the item or root fields as they now are, `before` as they were.
`reduce_frames` is the one pure fold from frames to state, so polling, streaming and the full read
cannot drift apart.
"""

from __future__ import annotations

import copy
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from domain_state.types import ActorRef


class _FrameBase(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    aggregate_id: str
    version: int
    seq: int
    op_id: str
    actor: ActorRef
    ai_assisted: bool
    reason: str | None = None
    verb: str | None = None
    """The domain verb this primitive op was expanded from, if any."""
    collection: str | None = None
    item_id: str | None = None
    before: dict[str, Any] | None = None
    after: dict[str, Any] | None = None
    at: datetime


class AggregateCreated(_FrameBase):
    """`after` is the full initial state, including empty collections."""

    type: Literal["aggregate_created"] = "aggregate_created"


class AggregateImported(_FrameBase):
    """R12 import: `after` is the full imported state. Folds like `aggregate_created`."""

    type: Literal["aggregate_imported"] = "aggregate_imported"


class RootUpdated(_FrameBase):
    """`after` holds the root fields (no collections); also emitted when a derived root field recomputes."""

    type: Literal["root_updated"] = "root_updated"


class RootTransitioned(_FrameBase):
    type: Literal["root_transitioned"] = "root_transitioned"
    transition: str


class ItemCreated(_FrameBase):
    type: Literal["item_created"] = "item_created"


class ItemUpdated(_FrameBase):
    """Also emitted for server-side changes: derived fields and regenerable flags (D12)."""

    type: Literal["item_updated"] = "item_updated"


class ItemTransitioned(_FrameBase):
    type: Literal["item_transitioned"] = "item_transitioned"
    transition: str


class VerdictSet(_FrameBase):
    type: Literal["verdict_set"] = "verdict_set"


class ItemMoved(_FrameBase):
    type: Literal["item_moved"] = "item_moved"


class ItemReparented(_FrameBase):
    type: Literal["item_reparented"] = "item_reparented"


class ItemDeleted(_FrameBase):
    """`after` is None. A delta cannot express removal, so `changes` answers with a full view instead."""

    type: Literal["item_deleted"] = "item_deleted"


Frame = Annotated[
    AggregateCreated
    | AggregateImported
    | RootUpdated
    | RootTransitioned
    | ItemCreated
    | ItemUpdated
    | ItemTransitioned
    | VerdictSet
    | ItemMoved
    | ItemReparented
    | ItemDeleted,
    Field(discriminator="type"),
]
FRAME_LIST = TypeAdapter(list[Frame])


class Delta(BaseModel):
    kind: Literal["delta"] = "delta"
    aggregate_id: str
    since_version: int
    version: int
    frames: list[Frame]


class FullView(BaseModel):
    """Returned by `changes` when a delta cannot be built: frames compacted away, or a delete in range."""

    kind: Literal["full"] = "full"
    aggregate_id: str
    version: int
    reason: Literal["compacted", "deleted_in_range"]
    aggregate: dict[str, Any]


Changes = Annotated[Delta | FullView, Field(discriminator="kind")]


def _position_key(item: dict[str, Any]) -> tuple[str, str]:
    return (item.get("position", ""), item.get("id", ""))


def reduce_frames(frames: list[Any], initial: dict[str, Any] | None = None) -> dict[str, Any]:
    """Fold frames onto `initial` (or onto nothing, if the first frame is `aggregate_created`)."""
    state: dict[str, Any] = copy.deepcopy(initial) if initial is not None else {}
    for frame in frames:
        if frame.type in ("aggregate_created", "aggregate_imported"):
            state = copy.deepcopy(frame.after)
        elif frame.type in ("root_updated", "root_transitioned"):
            state.update(copy.deepcopy(frame.after))
        else:
            items = [i for i in state.get(frame.collection, []) if i["id"] != frame.item_id]
            if frame.type != "item_deleted":
                items.append(copy.deepcopy(frame.after))
            items.sort(key=_position_key)
            state[frame.collection] = items
    return state
