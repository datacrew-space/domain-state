"""Ports the service depends on (R36, design D1/D5/D8). Adapters implement these; the core imports no adapter.

The storage seam is whole-aggregate compare-and-swap plus an append-only log: `Store.commit` writes the
new state, its frames and the idempotency record atomically, or raises `VersionConflictError`.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field

from domain_state.frames import FRAME_LIST, Frame
from domain_state.types import Principal, new_ulid, utcnow


class AggregateMeta(BaseModel):
    """What the Authorizer sees. `id` is None when the check is for creating a new aggregate."""

    model_config = ConfigDict(frozen=True)

    type: str
    id: str | None
    scope_id: str | None


class StoredAggregate(BaseModel):
    type: str
    id: str
    scope_id: str | None
    version: int
    state: dict[str, Any]


class OpRecord(BaseModel):
    """Idempotency record (D8): `(key, op_id)` -> the stored MutationResult. `key` is the aggregate id, or
    `create:<type>:<scope_id>:<actor_id>` (`import:...` for imports) for a request that makes a new aggregate.

    `(key, op_id)` is unique among live records, enforced by the store inside `commit`: a commit whose record
    collides with one that had not expired at `created_at` raises `OpRecordTakenError` and writes nothing. A
    record without `created_at` never replaces an existing one."""

    key: str
    op_id: str
    fingerprint: str
    result: dict[str, Any]
    expires_at: datetime
    created_at: datetime | None = None


class OutboxEntry(BaseModel):
    """One message to deliver after the commit that wrote it (R32). `topic` picks the handler ("frames" for
    event publishing, "citation_mirror" for the knowledge-base mirror); `key` is the consumer's idempotency key, since
    delivery is at-least-once. `attempts` and `claimed_until` are maintained by the store's claim."""

    id: str
    topic: str
    key: str
    aggregate_id: str
    version: int
    payload: dict[str, Any]
    created_at: datetime
    attempts: int = 0
    claimed_until: datetime | None = None


class Commit(BaseModel):
    """One atomic write. `expected_version` None means the aggregate must not exist yet.

    `outbox` entries are persisted in the same transaction as the state, frames and op record (R32, R36);
    a store that implements `OutboxStore` MUST write them atomically with the rest."""

    aggregate_id: str
    aggregate_type: str
    scope_id: str | None
    expected_version: int | None
    new_version: int
    state: dict[str, Any]
    frames: list[Frame]
    op_record: OpRecord | None
    outbox: list[OutboxEntry] = Field(default_factory=list)


@runtime_checkable
class Store(Protocol):
    async def load(self, aggregate_id: str) -> StoredAggregate | None: ...

    async def commit(self, commit: Commit) -> None:
        """Apply atomically, or raise `OpRecordTakenError` if `op_record`'s `(key, op_id)` is already held by a
        live record (checked first), or `VersionConflictError` if the stored version is not `expected_version`
        (or the aggregate already exists when `expected_version` is None). Either way nothing is written."""
        ...

    async def get_op_record(self, key: str, op_id: str, now: datetime) -> OpRecord | None:
        """The record, unless it is missing or past `expires_at`."""
        ...

    async def read_frames(self, aggregate_id: str, since_version: int) -> list[Frame] | None:
        """Every frame with version > since_version in (version, seq) order, or None if the store no longer
        holds all of them (compaction/retention)."""
        ...

    async def history(self, aggregate_id: str, item_id: str | None = None) -> list[Frame]:
        """Whatever frames are retained, optionally for one item, in (version, seq) order."""
        ...


@runtime_checkable
class OutboxStore(Protocol):
    """Optional second port for a `Store` that persists `Commit.outbox` (R32). Kept separate from `Store`
    so an adapter without an outbox still satisfies `Store`; the service then falls back to calling its
    EventSink directly after commit and cannot mirror citations.

    Delivery is at-least-once: an entry is claimed for `lease`, and one not marked done by then is
    claimable again."""

    async def claim_outbox(
        self, now: datetime, *, limit: int = 100, lease: timedelta = timedelta(minutes=5)
    ) -> list[OutboxEntry]:
        """Up to `limit` undelivered entries whose claim is absent or expired, oldest first. Each returned
        entry is stamped `claimed_until = now + lease` and `attempts += 1` in the store."""
        ...

    async def mark_outbox_done(self, entry_ids: list[str]) -> None:
        """Remove delivered entries. Unknown ids are ignored."""
        ...


class OutboxHandler(Protocol):
    """Delivers one outbox entry. Raising leaves the entry in the outbox for a later relay."""

    async def handle(self, entry: OutboxEntry) -> None: ...


FRAMES_TOPIC = "frames"
"""Outbox topic carrying one commit's frames to the EventSink."""


class OutboxMessage(BaseModel):
    """What an outbox producer (`AggregateType.outbox_producer`) asks to be sent; the service mints the entry.
    Messages for a topic with no handler on the service are not written."""

    topic: str
    key: str
    payload: dict[str, Any]


class OutboxReport(BaseModel):
    """What one `DomainService.relay_outbox` pass did: delivered entry ids, and failures by entry id."""

    delivered: list[str]
    failed: dict[str, str]


class EventSinkHandler:
    """Adapts an `EventSink` to the "frames" outbox topic."""

    def __init__(self, sink: EventSink) -> None:
        self.sink = sink

    async def handle(self, entry: OutboxEntry) -> None:
        await self.sink.publish(FRAME_LIST.validate_python(entry.payload["frames"]))


@runtime_checkable
class Authorizer(Protocol):
    """D5. A False from either call on an aggregate means the caller gets `not_found` (R23)."""

    async def can_read(self, principal: Principal, meta: AggregateMeta) -> bool: ...

    async def can_write(self, principal: Principal, meta: AggregateMeta) -> bool: ...


class AllowAllAuthorizer:
    """Every principal may read and write everything. For tests and single-tenant tools only."""

    async def can_read(self, principal: Principal, meta: AggregateMeta) -> bool:
        return True

    async def can_write(self, principal: Principal, meta: AggregateMeta) -> bool:
        return True


@runtime_checkable
class EventSink(Protocol):
    """Receives frames after a successful commit (projections, SSE). With an `OutboxStore` the frames go
    through the outbox (topic "frames"): a raising sink leaves them there for `DomainService.relay_outbox`
    and never fails the write. Without one, the sink is called directly and an error propagates after the
    write has landed (the pre-outbox behaviour)."""

    async def publish(self, frames: list[Frame]) -> None: ...


@runtime_checkable
class TurnLock(Protocol):
    """R17b. `acquire` returns a holder token, or None while another unexpired holder has `key`. A holder that
    never releases stops blocking at `now + ttl`. `release` with a token that no longer holds is a no-op."""

    async def acquire(self, key: str, *, ttl: timedelta, now: datetime) -> str | None: ...

    async def release(self, key: str, token: str) -> None: ...


@runtime_checkable
class InspectableTurnLock(TurnLock, Protocol):
    """A `TurnLock` that can also say who holds a key, for `DomainService.turn_holder`."""

    async def holder(self, key: str, *, now: datetime) -> str | None:
        """The token currently holding `key`, or None when it is free or its expiry has passed. A read only: it
        never takes, moves or frees the lock."""
        ...


class Clock(Protocol):
    def now(self) -> datetime: ...


class IdFactory(Protocol):
    def new_id(self) -> str: ...


class SystemClock:
    def now(self) -> datetime:
        return utcnow()


class UlidFactory:
    def new_id(self) -> str:
        return new_ulid()


DEFAULT_IDEMPOTENCY_RETENTION = timedelta(hours=24)
