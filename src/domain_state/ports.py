"""Ports the service depends on (R36, design D1/D5/D8). Adapters implement these; the core imports no adapter.

The storage seam is whole-aggregate compare-and-swap plus an append-only log: `Store.commit` writes the
new state, its frames and the idempotency record atomically, or raises `VersionConflictError`.
"""

from __future__ import annotations

from collections.abc import Sequence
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
    owner_id: str | None = None
    """Who owns the aggregate, on the commit that creates it (`expected_version` None); ignored afterwards. A
    `ListingStore` records it; other stores may ignore it."""
    at: datetime | None = None
    """When this commit was made: a `ListingStore`'s `updated_at` (and `created_at` on a create)."""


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


class ListedAggregate(BaseModel):
    """One row a `ListingStore` returns: the stored aggregate plus when it was created and last written. `state` is
    for the service to build a summary from; it never reaches a caller."""

    id: str
    type: str
    scope_id: str | None
    version: int
    state: dict[str, Any]
    created_at: datetime
    updated_at: datetime


class ListPosition(BaseModel):
    """Where a page ended: the `(updated_at, id)` of its last row. The next page starts strictly after it."""

    model_config = ConfigDict(frozen=True)

    updated_at: datetime
    id: str


class ListingBackfill(BaseModel):
    """What `ListingStore.backfill_listing` did: how many rows it gave an owner, how many it could not place (no
    creation frame left, or created by something other than a person) and the first few of those ids. A row it
    could not place is marked, so a later run does not look at it again and does not count it again."""

    updated: int
    skipped: int = 0
    skipped_sample: list[str] = Field(default_factory=list)


@runtime_checkable
class ListingStore(Protocol):
    """Optional port for a `Store` that can list a person's own aggregates. Kept separate from `Store` so a plugin
    written before listing existed still satisfies `Store`; listing it fails with `ListingNotSupportedError`.

    The owner is `Commit.owner_id` as written by the commit that created the aggregate: a store sets it once and a
    later commit never changes it (nor `created_at`); `Commit.at` becomes `updated_at` on every commit. A row with
    no owner is never listed."""

    async def list_owned(
        self, owner_id: str, types: Sequence[str], *, limit: int, after: ListPosition | None = None
    ) -> list[ListedAggregate]:
        """At most `limit` aggregates of `types` owned by `owner_id`, by `updated_at` then `id` descending, strictly
        after `after` when given. It filters by owner in the query itself, so no cursor can widen it."""
        ...

    async def backfill_listing(self) -> ListingBackfill:
        """For aggregates written before listing existed (no owner): set owner, `created_at` and, if unset,
        `updated_at` from the aggregate's creation frame, when a person created it. Repeatable and safe to run
        beside live writes: it works in batches and holds no store-wide lock across them. Rows that already have an
        owner are left alone, and rows that cannot be placed are marked so that a rerun skips them."""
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


class Creation(BaseModel):
    """What a `CreationPolicy` decided for one new aggregate. `owner_id` is the verified id of the person the record
    is for (an agent working for itself may be named, by its own `actor_id`). `items` maps a collection name to the items the server writes into it in the creating commit; their
    fields need not be writable by the caller's role. The engine sets the system fields every item has (`id`,
    `position`, `parent_id`, `verdict` and the rest of `ITEM_SYSTEM_FIELDS`) and the lifecycle state, so an item
    naming one of them is refused."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    owner_id: str = Field(min_length=1)
    items: dict[str, list[dict[str, Any]]] = Field(default_factory=dict)


@runtime_checkable
class CreationPolicy(Protocol):
    """Optional port (`DomainService(creation_policy=...)`): who owns a new aggregate when that is not its actor, and
    what the server writes into it at birth. Consulted by `create` only, after the authorizer allowed it.

    `principal` is the verified actor, who stays the actor on every frame. The person the record is for comes from
    what the app itself verified (their token), never from the request body. `scope_id` is the caller's input unless
    the app fixes it (`build_router(scope_dependency=...)`), so never derive an owner from it.

    Return None to keep the default (a human actor owns what they create; any other actor's record is owned by
    nobody). Raise a `DomainError` to refuse the create: nothing is written. It may be called more than once for one
    record (a dry run, a lost race between two requests with one op_id), so it must not write anything itself. It is
    not consulted when an op_id is replayed: the replay returns the first result."""

    async def for_create(self, principal: Principal, type_name: str, scope_id: str | None) -> Creation | None: ...


class CreationPolicyError(ValueError):
    """A `CreationPolicy` returned items the aggregate type cannot take: an unknown collection, or a field the engine
    sets itself. It is a bug in the app, not in the request; nothing is written."""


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
