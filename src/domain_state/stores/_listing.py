"""What the stores share for listing a person's own aggregates (not public API)."""

from __future__ import annotations

from datetime import datetime

from domain_state.frames import Frame
from domain_state.types import ActorKind

BACKFILL_BATCH = 500
"""How many un-owned aggregates a store's backfill reads per round trip."""


def legacy_fields(first: Frame | None, last: Frame | None) -> tuple[str, datetime, datetime] | None:
    """`(owner_id, created_at, last_written_at)` for an aggregate written before listing existed, read from its
    first and last retained frames; None when it cannot be told. The owner is the person who created it, so the
    first frame must be the creation (or import) frame, made by a human actor: after compaction the creation
    frame may be gone, and an aggregate an agent or the system created has no owner to guess."""
    if first is None or last is None or first.type not in ("aggregate_created", "aggregate_imported"):
        return None
    if first.actor.actor_kind is not ActorKind.human or not first.actor.actor_id:
        return None
    return first.actor.actor_id, first.at, last.at
