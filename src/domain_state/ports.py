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
    event publishing, "citation_mirror" for the mdrag mirror); `key` is the consumer's idempotency key, since
    delivery is at-least-once. `attempts`, `claimed_until` and `last_error` are maintained by the store: a
    claim stamps the first two, `record_outbox_failures` the last. The service writes a row that it will
    deliver inline already claimed (`attempts=1`, `claimed_until=now + lease`), so the relay cannot race it."""

    id: str
    topic: str
    key: str
    aggregate_id: str
    version: int
    payload: dict[str, Any]
    created_at: datetime
    attempts: int = 0
    claimed_until: datetime | None = None
    last_error: str | None = None


class DeadOutboxEntry(OutboxEntry):
    """An entry parked after `max_attempts` failed or abandoned deliveries (R32). It stays in the store, with
    its payload and `last_error`, until `replay_dead_outbox` hands it back; nothing deletes it."""

    dead_at: datetime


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

    Delivery is at-least-once, and every deliverer (the service's commit-time delivery and `relay_outbox`)
    claims a row before it delivers it: a claim is atomic, so one claim is one deliverer. A claim holds for
    `lease`; a row not marked done by then (a crashed worker) is claimable again. A row whose attempts reach
    the cap is moved to dead letters, never deleted."""

    async def claim_outbox(
        self,
        now: datetime,
        *,
        limit: int = 100,
        lease: timedelta = timedelta(minutes=5),
        max_attempts: int | None = None,
    ) -> list[OutboxEntry]:
        """Up to `limit` undelivered entries whose claim is absent or expired, oldest first. Each returned
        entry is stamped `claimed_until = now + lease` and `attempts += 1` in the store. With `max_attempts`,
        entries that already have that many attempts are not claimed. Two concurrent claims never return the
        same entry."""
        ...

    async def mark_outbox_done(self, entry_ids: list[str]) -> None:
        """Remove delivered entries. Unknown ids are ignored."""
        ...

    async def record_outbox_failures(self, errors: dict[str, str]) -> None:
        """Set `last_error` on each live entry named. The claim is kept, so the entry waits out its lease.
        Unknown ids are ignored."""
        ...

    async def park_exhausted_outbox(self, now: datetime, max_attempts: int) -> list[str]:
        """Move every entry with `attempts >= max_attempts` and no live claim (absent or expired at `now`) to
        dead letters, stamped `dead_at = now`, atomically with leaving the outbox. A live claim is left alone
        because its deliverer may still succeed. Returns the parked ids."""
        ...

    async def dead_outbox(self, *, limit: int = 100) -> list[DeadOutboxEntry]:
        """Dead letters, oldest `dead_at` first."""
        ...

    async def replay_dead_outbox(self, entry_ids: list[str]) -> list[str]:
        """Move the named dead letters back to the outbox with `attempts = 0`, no claim and no `last_error`,
        so the next relay delivers them. Returns the ids replayed; unknown ids are ignored."""
        ...


OUTBOX_STORE_METHODS: tuple[str, ...] = (
    "claim_outbox",
    "mark_outbox_done",
    "record_outbox_failures",
    "park_exhausted_outbox",
    "dead_outbox",
    "replay_dead_outbox",
)
"""Every method of `OutboxStore`. A store with none of them has no outbox; one with some but not all is a bug."""


class IncompleteOutboxStoreError(TypeError):
    """A store implements part of `OutboxStore` but not all of it, typically one written before a method was
    added. Raised when the service is built, because such a store would otherwise stop matching `OutboxStore`
    and the service would silently publish frames with no outbox (no retry, no mirror)."""

    def __init__(self, store: object, missing: list[str]) -> None:
        self.missing = missing
        super().__init__(
            f"{type(store).__name__} implements part of OutboxStore but is missing: {', '.join(missing)}. "
            "Implement them (see domain_state.ports.OutboxStore), or remove the outbox methods to run without one."
        )


def outbox_store_of(store: object) -> OutboxStore | None:
    """`store` as an `OutboxStore`, or None when it has no outbox methods at all. Raises
    `IncompleteOutboxStoreError` when it has some of them but not all."""
    present = [name for name in OUTBOX_STORE_METHODS if callable(getattr(store, name, None))]
    if not present:
        return None
    missing = sorted(set(OUTBOX_STORE_METHODS) - set(present))
    if missing:
        raise IncompleteOutboxStoreError(store, missing)
    return store  # type: ignore[return-value]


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
    """What one `DomainService.relay_outbox` pass did: delivered entry ids, failures by entry id, and the ids
    parked in dead letters because they reached the attempt cap."""

    delivered: list[str]
    failed: dict[str, str]
    dead: list[str] = Field(default_factory=list)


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
