"""What the stores share for listing a person's own aggregates (not public API)."""

from __future__ import annotations

from datetime import datetime
from typing import Protocol

from domain_state.frames import Frame
from domain_state.ports import ListingBackfill
from domain_state.types import ActorKind

BACKFILL_BATCH = 500
"""How many un-owned aggregates a store's backfill reads per round trip."""
SKIPPED_SAMPLE = 20
"""How many ids of rows that could not be placed a `ListingBackfill` carries; the rest are only counted."""


class BackfillSource(Protocol):
    """The three small steps a store gives `run_backfill`. Each is its own short store call (for SQLite its own
    lock hold), so a long backfill never blocks live reads and writes for longer than one step."""

    async def unplaced_ids(self, after_id: str, limit: int) -> list[str]:
        """Up to `limit` ids greater than `after_id`, in id order, of aggregates with no owner that no earlier
        backfill marked as unplaceable."""
        ...

    async def edge_frames(self, aggregate_id: str) -> tuple[Frame | None, Frame | None]:
        """The first and last retained frame of the aggregate (None when it has no frames)."""
        ...

    async def place(self, aggregate_id: str, fields: tuple[str, datetime, datetime] | None) -> bool:
        """Set owner, `created_at` and, if unset, `updated_at` from `fields` on a row that still has no owner; with
        None, mark the row unplaceable instead. True when this call changed the row."""
        ...


async def run_backfill(source: BackfillSource) -> ListingBackfill:
    """The one backfill loop every store uses: batches by id, one aggregate at a time, placing or marking each."""
    updated, skipped, sample, last_id = 0, 0, [], ""
    while True:
        ids = await source.unplaced_ids(last_id, BACKFILL_BATCH)
        if not ids:
            return ListingBackfill(updated=updated, skipped=skipped, skipped_sample=sample)
        last_id = ids[-1]
        for aggregate_id in ids:
            fields = legacy_fields(*await source.edge_frames(aggregate_id))
            changed = await source.place(aggregate_id, fields)
            if fields is not None:
                updated += changed
            elif changed:
                skipped += 1
                if len(sample) < SKIPPED_SAMPLE:
                    sample.append(aggregate_id)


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
