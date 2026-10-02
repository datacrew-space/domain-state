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
- `withdraw` archives by the stored `document_uid`. It never re-posts the Annotation (that would re-verify the
  quotation and 422 forever once the source drifted). A key with no stored uid was never mirrored: nothing to do.

Workarounds for mdrag gaps (jaewilson07/mdrag#1924): no archive by `(kind, idempotency_key)` (hence the ledger),
and an upsert does not carry `archived` (hence the conditional unarchive). The ledger MUST be durable in a host
that restarts: a lost ledger loses the uid of every live mirror.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from domain_state.mdrag.client import MdragClient, MdragCredential
from domain_state.mdrag.errors import MdragError, MdragNotFoundError, MirrorPayloadError, MirrorPrincipalError
from domain_state.ports import OutboxEntry

Provenance = Literal["reproducible", "ai_assisted", "human"]
Action = Literal["upsert", "withdraw"]


@dataclass(frozen=True)
class MirrorCaller:
    """Who a mirror write is made as. `credential` is forwarded to mdrag as given; `principal_id` is the stable
    id of the original actor (R21), recorded as the Annotation's `annotator_id`. Never an email."""

    credential: MdragCredential
    principal_id: str
    provenance: Provenance = "ai_assisted"


CallerForEntry = Callable[[OutboxEntry], Awaitable[MirrorCaller]]
"""The host's answer to "who is this entry mirrored as?". The outbox entry names the aggregate and version, so a
host can look the original actor up from its op log and mint or exchange the credential to go with it."""

CollectionForEntry = Callable[[OutboxEntry], str]


@dataclass(frozen=True)
class MirrorRecord:
    """What was last delivered for one key. `document_uid` is None for a key withdrawn before it was mirrored."""

    document_uid: str | None
    action: Action
    version: int


class MirrorLedger(Protocol):
    """Durable, per-key state of the mirror. Contract:

    - `exclusive(key)` gives mutual exclusion for that key across every delivery worker, held by the handler
      around its read, its mdrag call and its write. Without it a stale upsert and a withdraw of one key can run
      together, both read the old record, and the loser's side effect survives. In process that is a lock per
      key; across processes it is a row lock (e.g. `SELECT ... FOR UPDATE`) or an advisory lock.
    - `put` is durable before it returns. A ledger lost on restart loses the uid of every live mirror, so a
      host that restarts needs a store-backed one (follow-up: beside the outbox, in the transaction that
      acknowledges the entry). `InMemoryMirrorLedger` is a test helper, not for production.
    """

    def exclusive(self, key: str) -> AbstractAsyncContextManager[None]: ...

    async def get(self, key: str) -> MirrorRecord | None: ...

    async def put(self, key: str, record: MirrorRecord) -> None: ...


class InMemoryMirrorLedger:
    """Test helper: single process, lost on restart. Production hosts supply a durable `MirrorLedger`."""

    def __init__(self) -> None:
        self._records: dict[str, MirrorRecord] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    @asynccontextmanager
    async def exclusive(self, key: str) -> AsyncIterator[None]:
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            yield

    async def get(self, key: str) -> MirrorRecord | None:
        return self._records.get(key)

    async def put(self, key: str, record: MirrorRecord) -> None:
        self._records[key] = record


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
    """Test helper: lost on restart. Production hosts supply a durable `DeadLetterSink`."""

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
        async with self.ledger.exclusive(key):  # held across the read, the mdrag call and the write
            record = await self.ledger.get(key)
            if record is not None and (
                entry.version < record.version or (entry.version == record.version and record.action == action)
            ):
                return  # stale, or already delivered
            caller = await self._caller(entry)
            _require_principal_id(caller.principal_id)
            if action == "withdraw":
                await self._withdraw(key, record, entry, caller)
            else:
                await self._upsert(key, record, entry, caller)

    async def _upsert(self, key: str, record: MirrorRecord | None, entry: OutboxEntry, caller: MirrorCaller) -> None:
        uid = await self._client.upsert_annotation(caller.credential, self._annotation(key, entry, caller))
        if record is not None and record.action == "withdraw":
            await self._client.set_archived(caller.credential, uid, archived=False)
        await self.ledger.put(key, MirrorRecord(uid, "upsert", entry.version))

    async def _withdraw(self, key: str, record: MirrorRecord | None, entry: OutboxEntry, caller: MirrorCaller) -> None:
        uid = record.document_uid if record is not None else None
        if uid is not None:
            try:
                await self._client.set_archived(caller.credential, uid, archived=True)
            except MdragNotFoundError:
                pass  # the Annotation is already gone on mdrag's side: the withdraw is done
        await self.ledger.put(key, MirrorRecord(uid, "withdraw", entry.version))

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
