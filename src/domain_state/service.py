"""DomainService: the only write path (R11-R21), and the reads that go with it (R26, R27).

Every mutation, including each primitive op a verb expands to, goes through one engine pass (`_engine.py`):
load, authorize, check idempotency and version, apply ops in memory with field-class, lifecycle, ref
and guard checks, then one atomic `Store.commit` of state + frames + op record (D1). Nothing here
catches a DomainError except to retry a commutative CAS loss (D2) or to name a failing guard.
"""

from __future__ import annotations

import warnings
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Any

from pydantic import TypeAdapter, ValidationError
from pydantic_core import to_jsonable_python

from domain_state._listing import ListSummaryError, ListSummaryWarning, decode_cursor, encode_cursor, summarize
from domain_state.definition import AggregateType, Domain, OutlineExtrasError
from domain_state.errors import (
    DomainError,
    FieldNotWritableError,
    IdempotencyMismatchError,
    ListingNotSupportedError,
    NotFoundError,
    NotListableError,
    OpRecordTakenError,
    RefBrokenError,
    TurnInProgressError,
    TurnLockNotInspectableError,
    ValidationFailedError,
    VersionConflictError,
    VersionRequiredError,
)
from domain_state.frames import (
    Delta,
    Frame,
    FullView,
)
from domain_state.model import Verdict
from domain_state.ops import (
    CallVerb,
    ChangedItem,
    CreateItem,
    DeleteItem,
    ItemRead,
    ListPage,
    ListRow,
    Move,
    MutationResult,
    Op,
    OpContext,
    Outline,
    OutlineEntry,
    ReadResult,
    Reparent,
    SetVerdict,
    TransitionOp,
    UpdateItem,
    UpdateRoot,
    ViewResult,
)
from domain_state.patch import validation_error_from
from domain_state.ports import (
    DEFAULT_IDEMPOTENCY_RETENTION,
    FRAMES_TOPIC,
    AggregateMeta,
    Authorizer,
    Clock,
    Commit,
    CreationPolicy,
    EventSink,
    EventSinkHandler,
    IdFactory,
    InspectableTurnLock,
    ListingBackfill,
    ListingStore,
    ListPosition,
    OpRecord,
    OutboxEntry,
    OutboxHandler,
    OutboxMessage,
    OutboxReport,
    OutboxStore,
    Store,
    StoredAggregate,
    SystemClock,
    TurnLock,
    UlidFactory,
)
from domain_state.refs import RefResolver
from domain_state.turns import InMemoryTurnLock, Turn

DEFAULT_TURN_TTL = timedelta(minutes=5)
DEFAULT_LIST_LIMIT = 25
MAX_LIST_LIMIT = 100
from domain_state.types import ActorKind, Concurrency, Principal

_OPS = TypeAdapter(list[Op])


from domain_state._engine import Draft, _fingerprint, _touched, _Working

__all__ = ["DomainService", "Draft"]


class DomainService:
    """The only write path for a domain's aggregates, plus its reads.

    Every mutation takes an `OpContext`; every read takes the `Principal`. Aggregates the principal may
    not see raise `NotFoundError` (R23).
    """

    def __init__(
        self,
        domain: Domain,
        store: Store,
        authorizer: Authorizer,
        *,
        clock: Clock | None = None,
        ids: IdFactory | None = None,
        event_sink: EventSink | None = None,
        max_attempts: int = 5,
        idempotency_retention: timedelta = DEFAULT_IDEMPOTENCY_RETENTION,
        outbox_handlers: Mapping[str, OutboxHandler] | None = None,
        turn_lock: TurnLock | None = None,
        turn_ttl: timedelta = DEFAULT_TURN_TTL,
        ref_resolver: RefResolver | None = None,
        max_list_limit: int = MAX_LIST_LIMIT,
        creation_policy: CreationPolicy | None = None,
    ) -> None:
        self.domain = domain
        self.store = store
        self.authorizer = authorizer
        self.clock: Clock = clock or SystemClock()
        self.ids: IdFactory = ids or UlidFactory()
        self.event_sink = event_sink
        self.max_attempts = max_attempts
        self.idempotency_retention = idempotency_retention
        self.outbox_handlers: dict[str, OutboxHandler] = dict(outbox_handlers or {})
        if event_sink is not None:
            self.outbox_handlers.setdefault(FRAMES_TOPIC, EventSinkHandler(event_sink))
        self.turn_lock: TurnLock = turn_lock if turn_lock is not None else InMemoryTurnLock()
        self.turn_ttl = turn_ttl
        self.ref_resolver = ref_resolver
        self.max_list_limit = max_list_limit
        self.creation_policy = creation_policy
        self._outbox_store: OutboxStore | None = store if isinstance(store, OutboxStore) else None

    # --- loading and checks --------------------------------------------------------------------

    async def _load(
        self, at: AggregateType, aggregate_id: str, principal: Principal, *, write: bool
    ) -> StoredAggregate:
        stored = await self.store.load(aggregate_id)
        missing = NotFoundError(f"no {at.name} {aggregate_id}", hint="Check the id; you may not have access to it.")
        if stored is None or stored.type != at.name:
            raise missing
        meta = AggregateMeta(type=at.name, id=aggregate_id, scope_id=stored.scope_id)
        if not await self.authorizer.can_read(principal, meta):
            raise missing
        if write and not await self.authorizer.can_write(principal, meta):
            raise missing
        stored.state = at.cls.upcast(stored.state)
        return stored

    async def _replay(self, key: str, ctx: OpContext, fingerprint: str) -> MutationResult | None:
        record = await self.store.get_op_record(key, ctx.op_id, self.clock.now())
        if record is None:
            return None
        if record.fingerprint != fingerprint:
            raise IdempotencyMismatchError(f"op_id {ctx.op_id} was already used for a different request")
        return MutationResult.model_validate(record.result)

    def _record(self, key: str, ctx: OpContext, fingerprint: str, result: MutationResult) -> OpRecord:
        return OpRecord(
            key=key,
            op_id=ctx.op_id,
            fingerprint=fingerprint,
            result=result.model_dump(mode="json"),
            created_at=(now := self.clock.now()),
            expires_at=now + self.idempotency_retention,
        )

    async def _commit_new(
        self, work: _Working, key: str, ctx: OpContext, fingerprint: str, result: MutationResult
    ) -> MutationResult:
        """Commit a request that makes a new aggregate (create, import). If a racing request with the same op_id
        committed first, the store refuses this one atomically (finding 1) and the caller gets the winner's result:
        a replay, or `idempotency_mismatch` if the requests differ."""
        try:
            delivery = await self._commit(work, None, self._record(key, ctx, fingerprint, result))
        except OpRecordTakenError:
            replay = await self._replay(key, ctx, fingerprint)
            if replay is None:
                raise
            return replay
        return result.model_copy(update={"warnings": [*result.warnings, *delivery]}) if delivery else result

    async def _conflict(
        self,
        at: AggregateType,
        stored: StoredAggregate,
        touched: list[tuple[str | None, str]],
        since: int,
        message: str,
    ) -> VersionConflictError:
        """R15/R16: the 409 carries the current state of every touched item and whether any changed since."""
        current_items = []
        for collection, key_id in touched:
            if collection is None:
                item = {k: v for k, v in stored.state.items() if k not in at.collections}
            else:
                item = next((i for i in stored.state.get(collection, []) if i["id"] == key_id), None)
            current_items.append(ChangedItem(collection=collection, id=key_id, item=item).model_dump(mode="json"))
        frames = await self.store.read_frames(stored.id, since)
        if frames is None:
            changed = True
        else:
            keys = set(touched)
            changed = any((f.collection, f.item_id if f.item_id is not None else stored.id) in keys for f in frames)
        return VersionConflictError(
            message, current_version=stored.version, current_items=current_items, touched_items_changed=changed
        )

    async def _commit(self, work: _Working, stored: StoredAggregate | None, record: OpRecord | None) -> list[str]:
        """Write state, frames, op record and outbox entries in one store commit, then try to deliver the
        entries. Returns delivery warnings; a delivery failure never fails the write (R32)."""
        entries = self._outbox_entries(work) if self._outbox_store is not None else []
        await self.store.commit(
            Commit(
                aggregate_id=work.aggregate_id,
                aggregate_type=work.at.name,
                scope_id=work.state.get("scope_id"),
                owner_id=self._owner_of_new(work) if stored is None else None,
                at=work.now,
                expected_version=stored.version if stored is not None else None,
                new_version=work.new_version,
                state=work.state,
                frames=work.frames,
                op_record=record,
                outbox=entries,
            )
        )
        if self._outbox_store is None:
            if self.event_sink is not None:
                await self.event_sink.publish(list(work.frames))
            return []
        delivered, failed = await self._deliver(entries)
        await self._outbox_store.mark_outbox_done(delivered)
        return [f"outbox delivery deferred ({detail}); relay_outbox will retry it." for detail in failed.values()]

    @staticmethod
    def _owner_of_new(work: _Working) -> str | None:
        """Who owns an aggregate this commit creates: whoever the `CreationPolicy` named, else the person who made
        it, by their verified `actor_id`. Without a policy's answer an agent, system or link principal owns nothing,
        so what they create is not in anyone's list."""
        if work.owner_id is not None:
            return work.owner_id
        principal = work.ctx.principal
        return principal.actor_id if principal.actor_kind is ActorKind.human and principal.actor_id else None

    def _outbox_entries(self, work: _Working) -> list[OutboxEntry]:
        messages: list[OutboxMessage] = []
        if FRAMES_TOPIC in self.outbox_handlers:
            payload = {"frames": [f.model_dump(mode="json") for f in work.frames]}
            messages.append(
                OutboxMessage(topic=FRAMES_TOPIC, key=f"{work.aggregate_id}:{work.new_version}", payload=payload)
            )
        for producer in work.at.outbox_producers:
            messages.extend(producer(work.aggregate_id, list(work.frames), work.state))
        now = self.clock.now()
        return [
            OutboxEntry(
                id=self.ids.new_id(),
                topic=m.topic,
                key=m.key,
                aggregate_id=work.aggregate_id,
                version=work.new_version,
                payload=m.payload,
                created_at=now,
            )
            for m in messages
            if m.topic in self.outbox_handlers
        ]

    async def _deliver(self, entries: Sequence[OutboxEntry]) -> tuple[list[str], dict[str, str]]:
        delivered: list[str] = []
        failed: dict[str, str] = {}
        for entry in entries:
            handler = self.outbox_handlers.get(entry.topic)
            if handler is None:
                failed[entry.id] = f"{entry.topic}: no handler configured"
                continue
            try:
                await handler.handle(entry)
            # R32: a consumer failure must not fail the domain write. It is not swallowed: the entry stays in
            # the outbox (not marked done), the caller gets a warning, and relay_outbox replays it.
            except Exception as exc:  # noqa: BLE001
                failed[entry.id] = f"{entry.topic}: {type(exc).__name__}: {exc}"
            else:
                delivered.append(entry.id)
        return delivered, failed

    async def relay_outbox(self, *, limit: int = 100, lease: timedelta = timedelta(minutes=5)) -> OutboxReport:
        """The repair job (R32): claim undelivered outbox entries, deliver them, mark the delivered ones done.
        A failed entry stays claimed until `lease` runs out, then a later relay retries it."""
        if self._outbox_store is None:
            raise TypeError(f"{type(self.store).__name__} does not implement OutboxStore")
        entries = await self._outbox_store.claim_outbox(self.clock.now(), limit=limit, lease=lease)
        delivered, failed = await self._deliver(entries)
        await self._outbox_store.mark_outbox_done(delivered)
        return OutboxReport(delivered=delivered, failed=failed)

    # --- mutations -----------------------------------------------------------------------------

    async def create(
        self, type_name: str, data: dict[str, Any], ctx: OpContext, *, scope_id: str | None = None
    ) -> MutationResult:
        """Create an aggregate (commutative). Replaying the op_id returns the same aggregate.

        A `creation_policy` may name another owner than the actor and give the server items to write with it, in
        this one commit; see `CreationPolicy`. The owner is not part of the op_id's identity: a replay returns the
        first result, whoever the policy would name now."""
        at = self.domain.type(type_name)
        meta = AggregateMeta(type=type_name, id=None, scope_id=scope_id)
        if not await self.authorizer.can_write(ctx.principal, meta):
            raise NotFoundError(f"scope {scope_id} not found", hint="You may not have access to this scope.")
        key = self._new_aggregate_key("create", type_name, scope_id, ctx)
        fingerprint = _fingerprint(ctx, {"create": data, "scope_id": scope_id})
        if not ctx.dry_run and (replay := await self._replay(key, ctx, fingerprint)) is not None:
            return replay
        creation = None
        if self.creation_policy is not None:
            creation = await self.creation_policy.for_create(ctx.principal, type_name, scope_id)
        work = _Working(
            at, aggregate_id=self.ids.new_id(), state={}, version=0, ctx=ctx, now=self.clock.now(), ids=self.ids
        )
        work.create_root(data, scope_id)
        if creation is not None:
            work.owner_id = creation.owner_id
            work.create_server_items(creation.items)
        await self._before_commit(work)
        result = work.result([])
        if ctx.dry_run:
            return result.model_copy(update={"version": 0, "dry_run": True})
        return await self._commit_new(work, key, ctx, fingerprint, result)

    async def import_aggregate(
        self, type_name: str, data: dict[str, Any], ctx: OpContext, *, scope_id: str | None = None
    ) -> MutationResult:
        """R12: the human import path. Creates an aggregate from a whole document (its `id` included), owner
        roles only, logged as one `aggregate_imported` frame. Idempotent on op_id; refuses an id that already
        exists (409 `version_conflict` when the caller can read it, else the same 404 as a scope it may not write),
        so it never replaces anything. `base_version`, if sent, must be 0."""
        at = self.domain.type(type_name)
        if ctx.principal.role not in self.domain.owner_roles:
            raise FieldNotWritableError(
                f"role {ctx.principal.role} may not import",
                hint="Import is an owner-only migration path; agents build aggregates with create and item ops.",
            )
        if ctx.base_version not in (None, 0):
            raise ValidationFailedError("import only creates; base_version must be 0 or absent", field="base_version")
        aggregate_id = data.get("id")
        if not isinstance(aggregate_id, str) or not aggregate_id:
            raise ValidationFailedError("an imported document needs its id", field="id")
        if not await self.authorizer.can_write(
            ctx.principal, AggregateMeta(type=type_name, id=None, scope_id=scope_id)
        ):
            raise self._import_not_found(aggregate_id)
        key = self._new_aggregate_key("import", type_name, scope_id, ctx)
        fingerprint = _fingerprint(ctx, {"import": data, "scope_id": scope_id})
        if not ctx.dry_run and (replay := await self._replay(key, ctx, fingerprint)) is not None:
            return replay
        if (existing := await self.store.load(aggregate_id)) is not None:
            raise await self._import_taken(aggregate_id, existing, ctx.principal)
        work = _Working(at, aggregate_id=aggregate_id, state={}, version=0, ctx=ctx, now=self.clock.now(), ids=self.ids)
        work.import_root(data, scope_id)
        await self._before_commit(work)
        result = work.result([])
        if ctx.dry_run:
            return result.model_copy(update={"version": 0, "dry_run": True})
        try:
            return await self._commit_new(work, key, ctx, fingerprint, result)
        except VersionConflictError:
            # Another import of this id (under another op_id) committed between our load and our commit.
            if (existing := await self.store.load(aggregate_id)) is None:
                raise
            raise await self._import_taken(aggregate_id, existing, ctx.principal) from None

    @staticmethod
    def _import_not_found(aggregate_id: str) -> NotFoundError:
        """Finding 11: one opaque refusal for "you may not write that scope" and "that id is taken by an aggregate
        you cannot see", so import does not tell a caller which ids exist elsewhere."""
        return NotFoundError(
            f"cannot import {aggregate_id}: not found",
            hint="Import into a scope you own, with an id your own system minted.",
        )

    async def _import_taken(self, aggregate_id: str, existing: StoredAggregate, principal: Principal) -> DomainError:
        meta = AggregateMeta(type=existing.type, id=aggregate_id, scope_id=existing.scope_id)
        if not await self.authorizer.can_read(principal, meta):
            return self._import_not_found(aggregate_id)
        return VersionConflictError(
            f"aggregate {aggregate_id} already exists",
            current_version=existing.version,
            hint="Import never replaces; change an existing aggregate with operations.",
        )

    @staticmethod
    def _new_aggregate_key(kind: str, type_name: str, scope_id: str | None, ctx: OpContext) -> str:
        """Idempotency key for a request with no aggregate yet (finding 10). R17 scopes op_ids to an aggregate; a
        create has none, so the key is the nearest thing: the scope it lands in and the principal making it. Two
        callers in different scopes (or two principals) never collide on an op_id, and a mismatch can only come
        from the caller's own earlier request."""
        return f"{kind}:{type_name}:{scope_id or ''}:{ctx.principal.actor_id}"

    async def _before_commit(self, work: _Working) -> None:
        """Everything that runs on the proposed state after the ops and before the commit: item hooks (which may
        set server-owned fields), aggregate guards, then cross-aggregate ref checks."""
        await work.run_item_hooks()
        work.finish()
        if self.ref_resolver is not None:
            for field, ref, item_id in work.cross_refs:
                if not await self.ref_resolver.exists(ref, work.ctx.principal):
                    raise RefBrokenError(
                        f"{field} points at {ref.type} {ref.aggregate_id}"
                        + (f" item {ref.item_id}" if ref.item_id else "")
                        + ", which does not exist or is not visible to you",
                        field=field,
                        item_id=item_id,
                    )

    async def apply(self, type_name: str, aggregate_id: str, ops: Sequence[Any], ctx: OpContext) -> MutationResult:
        """Apply an ordered list of ops (a batch of one or more) atomically under one version bump."""
        at = self.domain.type(type_name)
        if not ops:
            raise ValidationFailedError("a batch needs at least one op")
        try:
            parsed = _OPS.validate_python(list(ops))
        except ValidationError as exc:
            raise validation_error_from(exc) from exc

        async def step(work: _Working) -> None:
            for op in parsed:
                await work.apply(op)

        return await self._mutate(
            at,
            aggregate_id,
            ctx,
            step,
            fingerprint=_fingerprint(ctx, [op.model_dump(mode="json") for op in parsed]),
            strict=any(self._concurrency_of(at, op) is Concurrency.strict for op in parsed),
            touched=_touched(at, parsed, aggregate_id),
        )

    async def complete_pending(
        self, type_name: str, aggregate_id: str, item_id: str, resolver_result: Any, ctx: OpContext
    ) -> MutationResult:
        """D13 / R6d: the host calls this when an item's dependency finishes (a cited source done ingesting).
        The item's collection hooks decide: complete it (running their checks, e.g. the quotation guard), leave it
        pending (no commit, a warning), or record a warning on it. The item is never dropped. Commutative: it only
        writes server-owned fields. For citations, `resolver_result` is a mapping from the document_id that finished
        to its `ResolvedSource | Pending | NotFound` (other cited documents are asked of the resolver); a bare result
        is refused and a mapping naming no document the item still cites changes nothing (finding 2)."""
        at = self.domain.type(type_name)

        async def step(work: _Working) -> None:
            await work.complete_pending(item_id, resolver_result)

        body = {"complete_pending": item_id, "result": to_jsonable_python(resolver_result)}
        return await self._mutate(
            at, aggregate_id, ctx, step, fingerprint=_fingerprint(ctx, body), strict=False, touched=[]
        )

    async def _mutate(
        self,
        at: AggregateType,
        aggregate_id: str,
        ctx: OpContext,
        step: Callable[[_Working], Awaitable[None]],
        *,
        fingerprint: str,
        strict: bool,
        touched: list[tuple[str | None, str]],
    ) -> MutationResult:
        """Load, check idempotency and version, run `step` on a working copy, commit with CAS (D2)."""
        for attempt in range(1, self.max_attempts + 1):
            stored = await self._load(at, aggregate_id, ctx.principal, write=True)
            if not ctx.dry_run and (replay := await self._replay(aggregate_id, ctx, fingerprint)) is not None:
                return replay
            warnings: list[str] = []
            if strict and ctx.base_version is None:
                raise VersionRequiredError(
                    "this operation is strict and needs base_version", current_version=stored.version
                )
            if ctx.base_version is not None and ctx.base_version != stored.version:
                if strict:
                    raise await self._conflict(
                        at,
                        stored,
                        touched,
                        ctx.base_version,
                        f"base_version {ctx.base_version} is stale; current version is {stored.version}",
                    )
                warnings.append(
                    f"base_version {ctx.base_version} was stale (now {stored.version}); applied as a commutative op."
                )
            work = _Working(
                at,
                aggregate_id=aggregate_id,
                state=stored.state,
                version=stored.version,
                ctx=ctx,
                now=self.clock.now(),
                ids=self.ids,
            )
            await step(work)
            await self._before_commit(work)
            if not work.frames:
                return MutationResult(
                    aggregate_id=aggregate_id,
                    version=stored.version,
                    op_id=ctx.op_id,
                    warnings=[*warnings, *work.warnings, "no changes"],
                    dry_run=ctx.dry_run,
                )
            result = work.result(warnings)
            if ctx.dry_run:
                return result.model_copy(update={"version": stored.version, "dry_run": True})
            try:
                delivery = await self._commit(work, stored, self._record(aggregate_id, ctx, fingerprint, result))
            except OpRecordTakenError:
                # A racing request with this op_id committed first (finding 1): answer with its result.
                if (replay := await self._replay(aggregate_id, ctx, fingerprint)) is None:
                    raise
                return replay
            except VersionConflictError:
                # D2: strict ops fall through to the next load, whose base_version check raises the rich 409;
                # commutative ops are re-applied on the new state, up to max_attempts.
                if attempt == self.max_attempts:
                    raise await self._conflict(
                        at,
                        await self._load(at, aggregate_id, ctx.principal, write=True),
                        touched,
                        stored.version,
                        f"gave up after {attempt} attempts: the aggregate kept changing",
                    ) from None
                continue
            return result.model_copy(update={"warnings": [*result.warnings, *delivery]}) if delivery else result
        raise AssertionError("unreachable")  # pragma: no cover

    def _concurrency_of(self, at: AggregateType, op: Any) -> Concurrency:
        if isinstance(op, CallVerb):
            verb = at.verbs.get(op.name)
            if verb is None:
                raise NotFoundError(f"{at.name} has no verb {op.name!r}")
            return verb.concurrency
        return at.concurrency_of(op.op)

    async def create_item(
        self,
        type_name: str,
        aggregate_id: str,
        collection: str,
        data: dict[str, Any],
        ctx: OpContext,
        *,
        parent_id: str | None = None,
    ) -> MutationResult:
        return await self.apply(
            type_name, aggregate_id, [CreateItem(collection=collection, data=data, parent_id=parent_id)], ctx
        )

    async def update_item(
        self, type_name: str, aggregate_id: str, collection: str, item_id: str, patch: dict[str, Any], ctx: OpContext
    ) -> MutationResult:
        return await self.apply(
            type_name, aggregate_id, [UpdateItem(collection=collection, item_id=item_id, patch=patch)], ctx
        )

    async def set_verdict(
        self,
        type_name: str,
        aggregate_id: str,
        collection: str,
        item_id: str,
        verdict: Verdict,
        ctx: OpContext,
        *,
        reason: str | None = None,
    ) -> MutationResult:
        op = SetVerdict(collection=collection, item_id=item_id, verdict=verdict, reason=reason)
        return await self.apply(type_name, aggregate_id, [op], ctx)

    async def move(
        self,
        type_name: str,
        aggregate_id: str,
        collection: str,
        item_id: str,
        ctx: OpContext,
        *,
        after_id: str | None = None,
        before_id: str | None = None,
    ) -> MutationResult:
        op = Move(collection=collection, item_id=item_id, after_id=after_id, before_id=before_id)
        return await self.apply(type_name, aggregate_id, [op], ctx)

    async def reparent(
        self, type_name: str, aggregate_id: str, collection: str, item_id: str, parent_id: str | None, ctx: OpContext
    ) -> MutationResult:
        op = Reparent(collection=collection, item_id=item_id, parent_id=parent_id)
        return await self.apply(type_name, aggregate_id, [op], ctx)

    async def update_root(
        self, type_name: str, aggregate_id: str, patch: dict[str, Any], ctx: OpContext
    ) -> MutationResult:
        return await self.apply(type_name, aggregate_id, [UpdateRoot(patch=patch)], ctx)

    async def transition(
        self,
        type_name: str,
        aggregate_id: str,
        name: str,
        ctx: OpContext,
        *,
        collection: str | None = None,
        item_id: str | None = None,
        fields: dict[str, Any] | None = None,
    ) -> MutationResult:
        op = TransitionOp(name=name, collection=collection, item_id=item_id, fields=fields or {})
        return await self.apply(type_name, aggregate_id, [op], ctx)

    async def delete_item(
        self, type_name: str, aggregate_id: str, collection: str, item_id: str, ctx: OpContext
    ) -> MutationResult:
        return await self.apply(type_name, aggregate_id, [DeleteItem(collection=collection, item_id=item_id)], ctx)

    async def call_verb(
        self,
        type_name: str,
        aggregate_id: str,
        name: str,
        ctx: OpContext,
        *,
        collection: str | None = None,
        item_id: str | None = None,
        args: dict[str, Any] | None = None,
    ) -> MutationResult:
        op = CallVerb(name=name, collection=collection, item_id=item_id, args=args or {})
        return await self.apply(type_name, aggregate_id, [op], ctx)

    batch = apply

    # --- turns (R17b) ---------------------------------------------------------------------------

    @asynccontextmanager
    async def turn(self, type_name: str, aggregate_id: str, principal: Principal) -> AsyncIterator[Turn]:
        """Hold the aggregate's turn lock for the body. A second concurrent turn raises `TurnInProgressError`
        (409). The lock expires `turn_ttl` after it was taken, so a crashed holder cannot block forever; a body
        that outlives the TTL is not interrupted, it just no longer excludes others. Mutations inside or outside
        a turn behave exactly as without one."""
        held = await self.begin_turn(type_name, aggregate_id, principal)
        try:
            yield held
        finally:
            await self.turn_lock.release(held.key, held.token)

    async def begin_turn(self, type_name: str, aggregate_id: str, principal: Principal) -> Turn:
        """Take the aggregate's turn lock and return it, for a turn that spans several calls (an HTTP turn).
        The caller releases it with `end_turn(..., turn.token)`, or it lapses at `turn.expires_at`. Raises
        `TurnInProgressError` while another unexpired turn holds it; `NotFoundError` if the caller cannot
        see and write the aggregate."""
        at = self.domain.type(type_name)
        await self._load(at, aggregate_id, principal, write=True)
        key = self._turn_key(at, aggregate_id)
        now = self.clock.now()
        token = await self.turn_lock.acquire(key, ttl=self.turn_ttl, now=now)
        if token is None:
            raise TurnInProgressError(
                f"another turn is in progress on {at.name} {aggregate_id}",
                hint="Wait for the current turn to finish (or its lock to expire), then retry.",
            )
        return Turn(key=key, token=token, expires_at=now + self.turn_ttl)

    async def end_turn(self, type_name: str, aggregate_id: str, token: str, principal: Principal) -> None:
        """Release a turn taken with `begin_turn`. A token that no longer holds the lock is a no-op, so a
        retried release is safe. `NotFoundError` if the caller cannot see and write the aggregate."""
        at = self.domain.type(type_name)
        await self._load(at, aggregate_id, principal, write=True)
        await self.turn_lock.release(self._turn_key(at, aggregate_id), token)

    async def turn_holder(self, type_name: str, aggregate_id: str) -> str | None:
        """The token of the turn that holds this aggregate's lock right now, or None when none does (free or
        lapsed). A read of the lock, no authorization: it names a holder, so callers must not expose the value.
        Compare it to the token a turn was given by `begin_turn` to ask whether that turn is the current holder.
        Raises `TurnLockNotInspectableError` when `turn_lock` has no `holder`."""
        at = self.domain.type(type_name)
        if not isinstance(self.turn_lock, InspectableTurnLock):
            raise TurnLockNotInspectableError("the service's turn lock cannot report who holds a key")
        return await self.turn_lock.holder(self._turn_key(at, aggregate_id), now=self.clock.now())

    @staticmethod
    def _turn_key(at: AggregateType, aggregate_id: str) -> str:
        return f"{at.name}:{aggregate_id}"

    # --- listing -------------------------------------------------------------------------------

    def require_listing(self) -> ListingStore:
        """The store as a `ListingStore`, or `ListingNotSupportedError` naming the store class."""
        if not isinstance(self.store, ListingStore):
            raise ListingNotSupportedError(
                f"{type(self.store).__name__} cannot list aggregates: implement ListingStore "
                "(list_owned and backfill_listing), or use a store that does (memory, sqlite, postgres, mongo)"
            )
        return self.store

    async def list_own(
        self, type_name: str, principal: Principal, *, limit: int | None = None, cursor: str | None = None
    ) -> ListPage:
        """The aggregates of `type_name` that `principal` owns, newest activity first, one page at a time.

        Found by the principal's verified `actor_id` (never an email), in the store's own query. `limit` is capped
        at `max_list_limit`; `cursor` is a previous page's `next_cursor`. The authorizer is still asked about every
        row, so a row it refuses is left out (a page may then be short while `next_cursor` is set). A write between
        two pages moves that row to the top, so a walk never repeats a row; one already passed can be missed."""
        at = self.domain.type(type_name)
        if not at.is_listable:
            raise NotListableError(f"{type_name} was not declared listable: call listable() on its aggregate type")
        store = self.require_listing()
        if limit is None:
            limit = min(DEFAULT_LIST_LIMIT, self.max_list_limit)
        elif limit < 1:
            raise ValidationFailedError("limit must be at least 1", field="limit")
        limit = min(limit, self.max_list_limit)
        owner_id = principal.actor_id
        after = decode_cursor(cursor, owner_id, type_name) if cursor is not None else None
        rows = await store.list_owned(owner_id, [type_name], limit=limit + 1, after=after) if owner_id else []
        more = len(rows) > limit
        rows = rows[:limit]
        items = []
        for row in rows:
            if not await self.authorizer.can_read(
                principal, AggregateMeta(type=type_name, id=row.id, scope_id=row.scope_id)
            ):
                continue
            state = at.cls.upcast(row.state)
            try:
                summary = summarize(at.list_summary, state)
            except ListSummaryError as err:
                # One bad row must not fail the page for its owner on every visit: it is listed with no summary
                # and a `ListSummaryWarning` names it (the repository's ruff base bans the standard logger).
                warnings.warn(
                    f"list summary left out for {type_name} {row.id}: {err}", ListSummaryWarning, stacklevel=2
                )
                summary = None
            items.append(
                ListRow(
                    id=row.id,
                    kind=type_name,
                    created_at=row.created_at,
                    updated_at=row.updated_at,
                    summary=summary,
                )
            )
        next_cursor = None
        if more:
            last = rows[-1]
            next_cursor = encode_cursor(ListPosition(updated_at=last.updated_at, id=last.id), owner_id, type_name)
        return ListPage(items=items, next_cursor=next_cursor)

    async def backfill_listing(self) -> ListingBackfill:
        """One-off setup for a database written before listing existed: give its aggregates an owner and times
        from their creation frames (see `ListingStore.backfill_listing`). Repeatable."""
        return await self.require_listing().backfill_listing()

    # --- reads ---------------------------------------------------------------------------------

    async def get(self, type_name: str, aggregate_id: str, principal: Principal) -> ReadResult:
        at = self.domain.type(type_name)
        stored = await self._load(at, aggregate_id, principal, write=False)
        return ReadResult(aggregate_id=aggregate_id, type=at.name, version=stored.version, aggregate=stored.state)

    async def get_item(
        self, type_name: str, aggregate_id: str, collection: str, item_id: str, principal: Principal
    ) -> ItemRead:
        at = self.domain.type(type_name)
        at.item_class(collection)
        stored = await self._load(at, aggregate_id, principal, write=False)
        for item in stored.state.get(collection, []):
            if item["id"] == item_id:
                return ItemRead(aggregate_id=aggregate_id, version=stored.version, collection=collection, item=item)
        raise NotFoundError(f"no {collection} item {item_id}", item_id=item_id)

    async def outline(self, type_name: str, aggregate_id: str, principal: Principal) -> Outline:
        at = self.domain.type(type_name)
        stored = await self._load(at, aggregate_id, principal, write=False)
        entries = []
        for collection, item_cls in at.collections.items():
            status_field = item_cls.lifecycle.field if item_cls.lifecycle is not None else None
            for item in stored.state.get(collection, []):
                entries.append(
                    OutlineEntry(
                        id=item["id"],
                        collection=collection,
                        title=item.get(item_cls.title_field) if item_cls.title_field else None,
                        verdict=item["verdict"],
                        status=item.get(status_field) if status_field else None,
                        parent_id=item.get("parent_id"),
                    )
                )
        lifecycle = at.cls.lifecycle
        base = {
            "aggregate_id": aggregate_id,
            "type": at.name,
            "version": stored.version,
            "status": stored.state.get(lifecycle.field) if lifecycle is not None else None,
            "counts": {c: len(stored.state.get(c, [])) for c in at.collections},
            "items": entries,
        }
        if at.outline_extras_fn is None:
            return Outline(**base)
        extras = at.outline_extras_fn(stored.state)
        if not isinstance(extras, dict):
            raise OutlineExtrasError(f"outline extras of {at.name} must return a dict, got {type(extras).__name__}")
        owned = sorted(base.keys() & extras.keys())
        if owned:
            raise OutlineExtrasError(f"outline extras of {at.name} may not set library fields {owned}")
        undeclared = sorted(extras.keys() - at.outline_model.model_fields.keys())
        if undeclared:
            raise OutlineExtrasError(
                f"outline extras of {at.name} returned fields {undeclared} that {at.outline_model.__name__} "
                "does not declare"
            )
        return at.outline_model(**base, **extras)

    async def history(
        self, type_name: str, aggregate_id: str, principal: Principal, *, item_id: str | None = None
    ) -> list[Frame]:
        at = self.domain.type(type_name)
        await self._load(at, aggregate_id, principal, write=False)
        return await self.store.history(aggregate_id, item_id)

    async def changes(
        self, type_name: str, aggregate_id: str, since_version: int, principal: Principal
    ) -> Delta | FullView:
        """R20: frames after `since_version`, or the full view when a delta cannot be built."""
        at = self.domain.type(type_name)
        stored = await self._load(at, aggregate_id, principal, write=False)
        if since_version < 0 or since_version > stored.version:
            raise ValidationFailedError(
                f"since_version must be between 0 and {stored.version}",
                field="since_version",
                current_version=stored.version,
            )
        frames = await self.store.read_frames(aggregate_id, since_version)
        reason = None
        if frames is None:
            reason = "compacted"
        elif any(f.type == "item_deleted" for f in frames):
            reason = "deleted_in_range"
        if reason is not None:
            return FullView(aggregate_id=aggregate_id, version=stored.version, reason=reason, aggregate=stored.state)
        return Delta(aggregate_id=aggregate_id, since_version=since_version, version=stored.version, frames=frames)

    async def view(self, type_name: str, aggregate_id: str, name: str, principal: Principal) -> ViewResult:
        """A declared derived view, computed on read (R27), with the version it was computed from."""
        at = self.domain.type(type_name)
        view = at.views.get(name)
        if view is None:
            raise NotFoundError(f"{at.name} has no view {name!r}")
        stored = await self._load(at, aggregate_id, principal, write=False)
        value = view.compute(at.cls.model_validate(stored.state))
        return ViewResult(aggregate_id=aggregate_id, view=name, version=stored.version, value=value)
