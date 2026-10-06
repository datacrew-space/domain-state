"""`CitationMirrorHandler`: delivers `citation_mirror` outbox entries to mdrag as Annotations (R32).

The wire contract (do not change it without a migration; changing the key orphans existing Annotations):

- `kind` is the plugin's owned Annotation kind, fixed per handler.
- `idempotency_key = "{aggregate_id}:{item_id}:{citation_id}"`. mdrag derives the Annotation's identity from
  `(kind, idempotency_key)`, so the same citation always lands on the same Annotation: a replay upserts.
  (`citation_id` is bare 24 hex per spec R32; mdrag's own helper prefixes `cit_`: mdrag#1924 settles one format.)
- the Annotation's Collection is stable per aggregate (mdrag refuses to move an Annotation between Collections).

Delivery is at-least-once and unordered, so the handler keeps a `MirrorLedger`, one record per key holding the
`document_uid` mdrag returned, the last delivered action and the commit version it came from:

- an entry older than the ledger's version for its key is stale and dropped, so a deferred upsert replayed after a
  later withdraw cannot bring the citation back (the ledger is the reconciliation against what was last delivered);
- `upsert` writes the Annotation and, only if this key's last delivered action was a withdraw, unarchives it. It
  never unarchives otherwise: mdrag archives an Annotation when its source Document is archived (#668), and that
  is not ours to undo;
- `withdraw` archives by the stored `document_uid`. It never re-posts the Annotation as the withdraw (that would
  re-verify the quotation and 422 forever once the source drifted). A key with no stored uid was never mirrored,
  unless an earlier upsert is still in flight (below).

Lost responses. Before each mdrag call the handler commits an in-flight intent for `(key, version, action)` (an
upsert's intent keeps the request it posts), and the `put` that records the outcome clears it. An upsert that mdrag
refuses (any 4xx) committed nothing, so its intent is abandoned before the error propagates, unless an earlier
attempt of the same upsert left it (that attempt may have landed). If mdrag commits an
upsert but its response is lost, the ledger has no uid and the intent survives. A withdraw that then arrives first
re-posts that idempotent upsert to learn the uid, and archives it. If the re-post is refused:

- 422 `cited_document_not_found`: the cited Document is gone, and mdrag's archive cascade (#668) has already hidden
  the Annotation. The withdraw is recorded as done.
- any other refusal (e.g. 422 `citation_quote_not_found` after the source drifted): the Annotation may still be
  live, and nothing here can archive it. The error propagates, so the withdraw is dead-lettered (or retried, if
  transient) with its intents kept, and a replay posts again.

Archive by `(kind, idempotency_key)` (mdrag#1924) would replace the re-post.

Workarounds for mdrag gaps (jaewilson07/mdrag#1924): no archive by `(kind, idempotency_key)` (hence the ledger and
the intents), and an upsert does not carry `archived` (hence the conditional unarchive). The ledger MUST be durable
in a host that restarts: a lost ledger loses the uid of every live mirror.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from domain_state.mdrag.client import MdragClient, MdragCredential
from domain_state.mdrag.errors import (
    MdragError,
    MdragNotFoundError,
    MdragRefusedError,
    MdragUnprocessableError,
    MirrorLeaseLostError,
    MirrorPayloadError,
    MirrorPrincipalError,
)
from domain_state.ports import OutboxEntry

_CITED_DOCUMENT_GONE = "cited_document_not_found"  # mdrag's 422 when an Annotation cites no live Document

Provenance = Literal["reproducible", "ai_assisted", "human"]
Action = Literal["upsert", "withdraw"]


@dataclass(frozen=True)
class MirrorCaller:
    """Who a mirror write is made as. `credential` is forwarded to mdrag as given; `principal_id` is the stable
    id of the write's principal (R21: `frame.actor.principal_id`, so the user for a delegated write, not the
    agent), recorded as the Annotation's `annotator_id`. Never an email."""

    credential: MdragCredential
    principal_id: str
    provenance: Provenance = "ai_assisted"


CallerForEntry = Callable[[OutboxEntry], Awaitable[MirrorCaller]]
"""The host's answer to "who is this entry mirrored as?". The outbox entry names the aggregate and version, so a
host can look the original write up from its op log (its frame's `actor.principal_id`) and mint or exchange the credential to go with it."""

CollectionForEntry = Callable[[OutboxEntry], str]


@dataclass(frozen=True)
class MirrorRecord:
    """What was last delivered for one key. `document_uid` is None for a key withdrawn before it was mirrored."""

    document_uid: str | None
    action: Action
    version: int


@dataclass(frozen=True)
class MirrorIntent:
    """A delivery in flight for one key: committed before the mdrag call, cleared by the `put` of its outcome.
    `request` is the Annotation an upsert posts (so it can be posted again); None for a withdraw."""

    action: Action
    version: int
    request: dict[str, Any] | None = None


class MirrorLease(Protocol):
    """One key, held: what `MirrorLedger.exclusive(key)` yields. Its writes land only while it is held.

    - `get()` is the key's committed record.
    - `intend(intent)` commits the intent before it returns, in its own transaction.
    - `put(record)` commits the record and clears every intent up to `record.version`, before it returns.
    - `pending_upsert(before_version)` is the newest upsert intent older than `before_version`, if any.
    - `abandon(intent)` deletes that one intent: its mdrag call was refused, so nothing of it is in flight.

    `intend`, `put` and `abandon` raise `MirrorLeaseLostError`, writing nothing, once the lease is not held: the block has
    exited, or the lease expired and another worker may hold the key."""

    async def get(self) -> MirrorRecord | None: ...

    async def intend(self, intent: MirrorIntent) -> None: ...

    async def put(self, record: MirrorRecord) -> None: ...

    async def pending_upsert(self, before_version: int) -> MirrorIntent | None: ...

    async def abandon(self, intent: MirrorIntent) -> None: ...


class MirrorLedger(Protocol):
    """Durable, per-key state of the mirror. Contract:

    - `exclusive(key)` gives mutual exclusion for that key across every delivery worker, held by the handler
      around its read, its mdrag call and its write, and yields the `MirrorLease` all writes go through. Without
      it a stale upsert and a withdraw of one key can run together, both read the old record, and the loser's
      side effect survives. Holding a key must not hold a database connection or transaction across the mdrag
      call; a store-backed ledger uses a lease row with a fencing token (`StoreMirrorLedger`). It is not reentrant:
      a task that enters `exclusive(key)` again for a key it already holds waits for itself, forever.
    - `get(key)` reads the committed record, holding nothing.
    - A ledger lost on restart loses the uid of every live mirror, so a host that restarts needs a store-backed
      one (`StoreMirrorLedger`, beside the outbox). `InMemoryMirrorLedger` is a test helper, not for production.
    """

    def exclusive(self, key: str) -> AbstractAsyncContextManager[MirrorLease]: ...

    async def get(self, key: str) -> MirrorRecord | None: ...


class InMemoryMirrorLedger:
    """Test helper: single process, lost on restart. Production hosts supply a durable `MirrorLedger`."""

    def __init__(self) -> None:
        self._records: dict[str, MirrorRecord] = {}
        self._intents: dict[str, list[MirrorIntent]] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    @asynccontextmanager
    async def exclusive(self, key: str) -> AsyncIterator[MirrorLease]:
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            lease = _InMemoryLease(self, key)
            try:
                yield lease
            finally:
                lease.held = False

    async def get(self, key: str) -> MirrorRecord | None:
        return self._records.get(key)


class _InMemoryLease:
    def __init__(self, ledger: InMemoryMirrorLedger, key: str) -> None:
        self._ledger = ledger
        self._key = key
        self.held = True

    def _check(self) -> None:
        if not self.held:
            raise MirrorLeaseLostError(f"mirror key {self._key!r}: written after its exclusive block exited")

    async def get(self) -> MirrorRecord | None:
        return self._ledger._records.get(self._key)

    async def intend(self, intent: MirrorIntent) -> None:
        self._check()
        self._ledger._intents.setdefault(self._key, []).append(intent)

    async def put(self, record: MirrorRecord) -> None:
        self._check()
        self._ledger._records[self._key] = record
        kept = [i for i in self._ledger._intents.get(self._key, []) if i.version > record.version]
        self._ledger._intents[self._key] = kept

    async def pending_upsert(self, before_version: int) -> MirrorIntent | None:
        upserts = [
            i for i in self._ledger._intents.get(self._key, []) if i.action == "upsert" and i.version < before_version
        ]
        return max(upserts, key=lambda i: i.version, default=None)

    async def abandon(self, intent: MirrorIntent) -> None:
        self._check()
        intents = self._ledger._intents.get(self._key, [])
        self._ledger._intents[self._key] = [
            i for i in intents if (i.version, i.action) != (intent.version, intent.action)
        ]


@dataclass(frozen=True)
class DeadLetter:
    """An entry no retry can deliver, kept whole so it can be replayed once the cause is fixed. `message` is
    `str(error)`, which never carries mdrag's detail."""

    entry: OutboxEntry
    error_type: str
    message: str


DeadLetterSink = Callable[[OutboxEntry, MdragError], Awaitable[None]]
"""Where a permanently failed entry goes. Must be durable in a host that restarts."""


@dataclass
class InMemoryDeadLetters:
    """Test helper: lost on restart. Production hosts use `StoreDeadLetters` or their own durable sink."""

    letters: list[DeadLetter] = field(default_factory=list)

    async def __call__(self, entry: OutboxEntry, error: MdragError) -> None:
        self.letters.append(DeadLetter(entry, type(error).__name__, str(error)))


async def replay_dead_letters(handler: CitationMirrorHandler, letters: Iterable[DeadLetter]) -> None:
    """Hand dead-lettered entries back to `handler`, e.g. after the cause (a kind registration, a Collection
    mismatch) is fixed. An entry that fails permanently again is dead-lettered again; a transient failure
    raises, leaving the rest for a later call. The ledger still drops any entry older than what it holds."""
    for letter in letters:
        await handler.handle(letter.entry)


_REQUIRED = ("aggregate_id", "item_id", "citation_id", "action", "citation")


class CitationMirrorHandler:
    """An `OutboxHandler` for `CITATION_MIRROR_TOPIC`.

    A transient failure (mdrag down, credential expired, write not yet granted, app disabled) raises, so the outbox keeps the
    entry for the repair relay; the service turns that into a warning, never a failed domain write. A permanent one
    (`MdragError.permanent`: bad payload, email principal, 409, 422, `owned_kind_not_owned`,
    `app_credential_not_allowed_for_slug`) is handed to `dead_letters` and
    the entry is acknowledged, so it cannot retry forever."""

    def __init__(
        self,
        client: MdragClient,
        *,
        kind: str,
        collection_id: str | CollectionForEntry,
        caller: CallerForEntry,
        annotator_version: str,
        ledger: MirrorLedger,
        dead_letters: DeadLetterSink,
    ) -> None:
        self._client = client
        self._kind = kind
        self._collection = collection_id if callable(collection_id) else (lambda _entry: collection_id)
        self._caller = caller
        self._annotator_version = annotator_version
        self.ledger = ledger
        self.dead_letters = dead_letters

    async def handle(self, entry: OutboxEntry) -> None:
        try:
            await self._deliver(entry)
        except MdragError as error:
            if not error.permanent:
                raise
            await self.dead_letters(entry, error)

    async def _deliver(self, entry: OutboxEntry) -> None:
        p = entry.payload
        missing = [k for k in _REQUIRED if k not in p]
        if missing:
            raise MirrorPayloadError(f"outbox entry {entry.id} lacks {', '.join(missing)}")
        action = p["action"]
        if action not in ("upsert", "withdraw"):
            raise MirrorPayloadError(f"outbox entry {entry.id}: unknown mirror action {action!r}")
        key = f"{p['aggregate_id']}:{p['item_id']}:{p['citation_id']}"
        async with self.ledger.exclusive(key) as lease:  # held across the read, the mdrag call and the write
            record = await lease.get()
            if record is not None and (
                entry.version < record.version or (entry.version == record.version and record.action == action)
            ):
                return  # stale, or already delivered
            caller = await self._caller(entry)
            _require_principal_id(caller.principal_id)
            if action == "withdraw":
                await self._withdraw(lease, record, entry, caller)
            else:
                await self._upsert(lease, key, record, entry, caller)

    async def _upsert(
        self, lease: MirrorLease, key: str, record: MirrorRecord | None, entry: OutboxEntry, caller: MirrorCaller
    ) -> None:
        request = self._annotation(key, entry, caller)
        intent = MirrorIntent("upsert", entry.version, request)
        earlier = await lease.pending_upsert(entry.version + 1)
        retried = earlier is not None and earlier.version == entry.version  # an earlier attempt's response was lost
        await lease.intend(intent)
        try:
            uid = await self._client.upsert_annotation(caller.credential, request)
        except MdragRefusedError:
            # mdrag answered and committed nothing, so unless an earlier attempt of this upsert may have landed, it
            # is not in flight: a later withdraw of the key must not re-post it (dead-lettered or retried)
            if not retried:
                await lease.abandon(intent)
            raise
        if record is not None and record.action == "withdraw":
            await self._client.set_archived(caller.credential, uid, archived=False)
        await lease.put(MirrorRecord(uid, "upsert", entry.version))

    async def _withdraw(
        self, lease: MirrorLease, record: MirrorRecord | None, entry: OutboxEntry, caller: MirrorCaller
    ) -> None:
        await lease.intend(MirrorIntent("withdraw", entry.version))
        uid = record.document_uid if record is not None else None
        if uid is None:
            uid = await self._uid_of_lost_upsert(lease, entry, caller)
        if uid is not None:
            try:
                await self._client.set_archived(caller.credential, uid, archived=True)
            except MdragNotFoundError:
                pass  # the Annotation is already gone on mdrag's side: the withdraw is done
        await lease.put(MirrorRecord(uid, "withdraw", entry.version))

    async def _uid_of_lost_upsert(self, lease: MirrorLease, entry: OutboxEntry, caller: MirrorCaller) -> str | None:
        """The uid of an earlier upsert of this key whose response was lost (mdrag may have committed it), learned
        by posting the same idempotent request again. None when no upsert is in flight, or when the cited Document
        is gone (mdrag's archive cascade, #668, already hid the Annotation). Any other refusal propagates: the
        Annotation may still be live, so the withdraw is not done, and its intents stay for a replay.
        Archive by (kind, idempotency_key) would replace this (jaewilson07/mdrag#1924)."""
        pending = await lease.pending_upsert(entry.version)
        if pending is None or pending.request is None:
            return None
        try:
            return await self._client.upsert_annotation(caller.credential, pending.request)
        except MdragUnprocessableError as error:
            if error.error_code == _CITED_DOCUMENT_GONE:
                return None
            raise

    def _annotation(self, key: str, entry: OutboxEntry, caller: MirrorCaller) -> dict[str, Any]:
        p = entry.payload
        citation = p["citation"]
        support = {
            "document_uid": citation["document_id"],  # mdrag's Annotation_Support holds the Document's Mongo _id
            "polarity": citation.get("polarity", "supports"),
            "quotation": citation["quotation"],
            "locator": citation.get("locator"),
            "content_hash": None,  # mdrag pins the cited Document's own hash; ours would be a different function
        }
        return {
            "kind": self._kind,
            "idempotency_key": key,
            "collection_id": self._collection(entry),
            "annotates": [support],
            "payload": {
                "aggregate_id": p["aggregate_id"],
                "collection": p.get("collection"),
                "item_id": p["item_id"],
                "citation_id": p["citation_id"],
            },
            "content": f"> {' '.join(str(citation['quotation']).split())}",
            "provenance": caller.provenance,
            "annotator_id": caller.principal_id,
            "annotator_version": self._annotator_version,
        }


def _require_principal_id(principal_id: str) -> None:
    if not principal_id or "@" in principal_id:
        raise MirrorPrincipalError("the mirror's actor must be a stable principal id, not an email or empty (R21)")
