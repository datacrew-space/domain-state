"""Reference `Store` and `OutboxStore`: CAS on the aggregate version, frames, op records and outbox in dicts.

Every commit is checked and applied under one lock, so state, log, op record and outbox entries land
together or not at all; the op-record uniqueness check (D8) is part of that check-and-set. `compact` and `run_before_next_commit` are test hooks for retention and CAS races.
"""

from __future__ import annotations

import asyncio
import copy
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta

from domain_state.errors import OpRecordTakenError, VersionConflictError
from domain_state.frames import Frame
from domain_state.ports import Commit, DeadOutboxEntry, OpRecord, OutboxEntry, StoredAggregate


class InMemoryStore:
    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._aggregates: dict[str, StoredAggregate] = {}
        self._frames: dict[str, list[Frame]] = {}
        self._floor: dict[str, int] = {}
        self._op_records: dict[tuple[str, str], OpRecord] = {}
        self._outbox: dict[str, OutboxEntry] = {}
        self._dead: dict[str, DeadOutboxEntry] = {}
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
        self,
        now: datetime,
        *,
        limit: int = 100,
        lease: timedelta = timedelta(minutes=5),
        max_attempts: int | None = None,
    ) -> list[OutboxEntry]:
        async with self._lock:
            ready = [
                e
                for e in self._outbox.values()
                if (e.claimed_until is None or e.claimed_until <= now)
                and (max_attempts is None or e.attempts < max_attempts)
            ]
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

    async def record_outbox_failures(self, errors: dict[str, str]) -> None:
        async with self._lock:
            for entry_id, error in errors.items():
                if (entry := self._outbox.get(entry_id)) is not None:
                    entry.last_error = error

    async def park_exhausted_outbox(self, now: datetime, max_attempts: int) -> list[str]:
        async with self._lock:
            exhausted = sorted(
                (
                    e
                    for e in self._outbox.values()
                    if e.attempts >= max_attempts and (e.claimed_until is None or e.claimed_until <= now)
                ),
                key=lambda e: (e.created_at, e.id),
            )
            for entry in exhausted:
                del self._outbox[entry.id]
                self._dead[entry.id] = DeadOutboxEntry(**entry.model_dump(), dead_at=now)
            return [e.id for e in exhausted]

    async def dead_outbox(self, *, limit: int = 100) -> list[DeadOutboxEntry]:
        async with self._lock:
            dead = sorted(self._dead.values(), key=lambda e: (e.dead_at, e.id))
            return [e.model_copy(deep=True) for e in dead[:limit]]

    async def replay_dead_outbox(self, entry_ids: list[str]) -> list[str]:
        async with self._lock:
            replayed = []
            for entry_id in entry_ids:
                if (dead := self._dead.pop(entry_id, None)) is not None:
                    fields = dead.model_dump(exclude={"dead_at"})
                    fields.update(attempts=0, claimed_until=None, last_error=None)
                    self._outbox[entry_id] = OutboxEntry(**fields)
                    replayed.append(entry_id)
            return replayed

    # --- test hooks -------------------------------------------------------------------------------

    def compact(self, aggregate_id: str, through_version: int) -> None:
        """Drop frames with version <= through_version, as a retention job would."""
        self._frames[aggregate_id] = [f for f in self._frames.get(aggregate_id, []) if f.version > through_version]
        self._floor[aggregate_id] = max(self._floor.get(aggregate_id, 0), through_version)

    def run_before_next_commit(self, action: Callable[[], Awaitable[object]]) -> None:
        """Simulate another writer winning the race: `action` (typically another service write) runs after
        the next commit's caller has loaded and applied, but before its CAS check, so that CAS loses."""
        self._before_commit.append(action)
