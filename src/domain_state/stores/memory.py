"""Reference `Store` and `OutboxStore`: CAS on the aggregate version, frames, op records and outbox in dicts.

Every commit is checked and applied under one lock, so state, log, op record and outbox entries land
together or not at all; the op-record uniqueness check (D8) is part of that check-and-set. `compact` and `run_before_next_commit` are test hooks for retention and CAS races.
"""

from __future__ import annotations

import asyncio
import copy
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from domain_state.errors import OpRecordTakenError, VersionConflictError
from domain_state.frames import Frame
from domain_state.ports import (
    Commit,
    ListedAggregate,
    ListingBackfill,
    ListPosition,
    OpRecord,
    OutboxEntry,
    StoredAggregate,
)
from domain_state.stores._listing import run_backfill


@dataclass
class _Listing:
    owner_id: str | None
    created_at: datetime | None
    updated_at: datetime | None
    checked: bool = False


class InMemoryStore:
    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._aggregates: dict[str, StoredAggregate] = {}
        self._frames: dict[str, list[Frame]] = {}
        self._floor: dict[str, int] = {}
        self._listing: dict[str, _Listing] = {}
        self._op_records: dict[tuple[str, str], OpRecord] = {}
        self._outbox: dict[str, OutboxEntry] = {}
        self._before_commit: list[Callable[[], Awaitable[object]]] = []
        self._in_hook = False

    async def load(self, aggregate_id: str) -> StoredAggregate | None:
        stored = self._aggregates.get(aggregate_id)
        return stored.model_copy(deep=True) if stored is not None else None

    async def commit(self, commit: Commit) -> None:
        if self._before_commit and not self._in_hook:
            self._in_hook = True
            try:
                await self._before_commit.pop(0)()
            finally:
                self._in_hook = False
        async with self._lock:
            record = commit.op_record
            if record is not None:
                held = self._op_records.get((record.key, record.op_id))
                if held is not None and (record.created_at is None or held.expires_at > record.created_at):
                    raise OpRecordTakenError(f"op_id {record.op_id} is already recorded under {record.key}")
            current = self._aggregates.get(commit.aggregate_id)
            current_version = current.version if current is not None else None
            if current_version != commit.expected_version:
                raise VersionConflictError(
                    f"aggregate {commit.aggregate_id} is at version {current_version}, "
                    f"expected {commit.expected_version}",
                    current_version=current_version,
                )
            self._aggregates[commit.aggregate_id] = StoredAggregate(
                type=commit.aggregate_type,
                id=commit.aggregate_id,
                scope_id=commit.scope_id,
                version=commit.new_version,
                state=copy.deepcopy(commit.state),
            )
            if current is None:
                self._listing[commit.aggregate_id] = _Listing(commit.owner_id, commit.at, commit.at)
            elif commit.at is not None:
                self._listing[commit.aggregate_id].updated_at = commit.at
            self._frames.setdefault(commit.aggregate_id, []).extend(commit.frames)
            if record is not None:
                self._op_records[(record.key, record.op_id)] = record
            for entry in commit.outbox:
                self._outbox[entry.id] = entry.model_copy(deep=True)

    async def get_op_record(self, key: str, op_id: str, now: datetime) -> OpRecord | None:
        record = self._op_records.get((key, op_id))
        if record is None or record.expires_at <= now:
            return None
        return record

    async def read_frames(self, aggregate_id: str, since_version: int) -> list[Frame] | None:
        if since_version < self._floor.get(aggregate_id, 0):
            return None
        return [f for f in self._frames.get(aggregate_id, []) if f.version > since_version]

    async def history(self, aggregate_id: str, item_id: str | None = None) -> list[Frame]:
        frames = self._frames.get(aggregate_id, [])
        return [f for f in frames if item_id is None or f.item_id == item_id]

    async def claim_outbox(
        self, now: datetime, *, limit: int = 100, lease: timedelta = timedelta(minutes=5)
    ) -> list[OutboxEntry]:
        async with self._lock:
            ready = [e for e in self._outbox.values() if e.claimed_until is None or e.claimed_until <= now]
            ready.sort(key=lambda e: (e.created_at, e.id))
            claimed = []
            for entry in ready[:limit]:
                entry.claimed_until = now + lease
                entry.attempts += 1
                claimed.append(entry.model_copy(deep=True))
            return claimed

    async def mark_outbox_done(self, entry_ids: list[str]) -> None:
        async with self._lock:
            for entry_id in entry_ids:
                self._outbox.pop(entry_id, None)

    # --- ListingStore port ------------------------------------------------------------------------

    async def list_owned(
        self, owner_id: str, types: Sequence[str], *, limit: int, after: ListPosition | None = None
    ) -> list[ListedAggregate]:
        async with self._lock:
            found = []
            for aggregate_id, meta in self._listing.items():
                stored = self._aggregates[aggregate_id]
                if meta.owner_id is None or meta.owner_id != owner_id or stored.type not in types:
                    continue
                if meta.created_at is None or meta.updated_at is None:
                    continue
                if after is not None and (meta.updated_at, aggregate_id) >= (after.updated_at, after.id):
                    continue
                found.append(
                    ListedAggregate(
                        id=aggregate_id,
                        type=stored.type,
                        scope_id=stored.scope_id,
                        version=stored.version,
                        state=copy.deepcopy(stored.state),
                        created_at=meta.created_at,
                        updated_at=meta.updated_at,
                    )
                )
            found.sort(key=lambda row: (row.updated_at, row.id), reverse=True)
            return found[:limit]

    async def backfill_listing(self) -> ListingBackfill:
        return await run_backfill(self)

    async def unplaced_ids(self, after_id: str, limit: int) -> list[str]:
        async with self._lock:
            ids = sorted(i for i, meta in self._listing.items() if meta.owner_id is None and not meta.checked)
            return [i for i in ids if i > after_id][:limit]

    async def edge_frames(self, aggregate_id: str) -> tuple[Frame | None, Frame | None]:
        async with self._lock:
            frames = self._frames.get(aggregate_id, [])
            return (frames[0], frames[-1]) if frames else (None, None)

    async def place(self, aggregate_id: str, fields: tuple[str, datetime, datetime] | None) -> bool:
        async with self._lock:
            meta = self._listing[aggregate_id]
            if meta.owner_id is not None or meta.checked:
                return False
            if fields is None:
                meta.checked = True
            else:
                meta.owner_id, meta.created_at = fields[0], fields[1]
                meta.updated_at = meta.updated_at or fields[2]
            return True

    # --- test hooks -------------------------------------------------------------------------------

    def compact(self, aggregate_id: str, through_version: int) -> None:
        """Drop frames with version <= through_version, as a retention job would."""
        self._frames[aggregate_id] = [f for f in self._frames.get(aggregate_id, []) if f.version > through_version]
        self._floor[aggregate_id] = max(self._floor.get(aggregate_id, 0), through_version)

    def run_before_next_commit(self, action: Callable[[], Awaitable[object]]) -> None:
        """Simulate another writer winning the race: `action` (typically another service write) runs after
        the next commit's caller has loaded and applied, but before its CAS check, so that CAS loses."""
        self._before_commit.append(action)
