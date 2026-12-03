"""`Store` and `OutboxStore` on MongoDB via pymongo's `AsyncMongoClient` (the `mongo` extra).

`commit` is one multi-document transaction (`AsyncClientSession.with_transaction`): the op record claim, the CAS
on the aggregate version, the frame inserts and the outbox inserts land together or not at all (R32, R36). That
needs a replica set or a sharded cluster, so `open()` refuses a standalone server with
`MongoTransactionsUnsupportedError`. `with_transaction` retries the callback only for errors MongoDB labels
`TransientTransactionError` (and a commit labelled `UnknownTransactionCommitResult`); nothing else is retried here
beyond pymongo's own retryable reads and writes. Every call carries a deadline (`MongoSettings.timeout_ms`: the
client's `timeoutMS` for each command, and `pymongo.timeout` over a whole transaction, retries included). Writes are
majority and reads are primary whatever the URI says, and the pool is bounded by `MongoSettings.max_pool_size`
(default 10: the server is shared).

A driver error from any public method is re-raised as a named `MongoStoreError` with only the exception's type name
and the server's error code (`MongoConnectionError`, `MongoAuthorizationError`, `MongoOperationError`; a commit that
may have landed is `MongoCommitUnknownError`). The one exception is a unique-index violation on insert (the same
frame twice), which stays pymongo's `DuplicateKeyError` or `BulkWriteError`.

Values are stored so a caller can never act on the query language and so no key is ever a field name: state,
frame bodies, op-record results and outbox payloads are one JSON text each (dots, dollar signs and Unicode in
keys survive exactly), and every datetime is fixed-width UTC text (microseconds survive, BSON dates keep only
milliseconds, and the text sorts as time). Filters are built from literals plus identifiers that `_text` has
checked are `str`, so a dict like `{"$ne": None}` is refused, never evaluated.

Indexes are created by the explicit, repeatable `MongoStore.setup()` (or `ensure_indexes`), not on first use;
`open()` refuses a database where they are missing or defined differently (`MongoNotSetUpError`: keys in order and
uniqueness are checked, not only names), and `setup()` refuses to replace a differing index
(`MongoIndexConflictError`). Connection details live in
`MongoSettings.uri` (a `SecretStr`) and never reach an error message (this module logs nothing: the repository's
ruff base bans the standard `logging` module and the organisation's logging package is not a dependency yet).
"""

from __future__ import annotations

import asyncio
import functools
import json
import os
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, TypeVar

from pydantic import BaseModel, ConfigDict, Field, SecretStr
from pymongo import ASCENDING, DESCENDING, AsyncMongoClient, IndexModel, ReadPreference
from pymongo import timeout as call_deadline
from pymongo.asynchronous.client_session import AsyncClientSession
from pymongo.asynchronous.collection import AsyncCollection
from pymongo.errors import (
    BulkWriteError,
    ConfigurationError,
    ConnectionFailure,
    DocumentTooLarge,
    DuplicateKeyError,
    OperationFailure,
    PyMongoError,
)
from pymongo.read_concern import ReadConcern
from pymongo.write_concern import WriteConcern

from domain_state.errors import OpRecordTakenError, VersionConflictError
from domain_state.frames import FRAME_LIST, Frame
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

_T = TypeVar("_T")

_MIN_WIRE_VERSION = 8  # MongoDB 4.2: transactions on replica sets and sharded clusters
_NAMESPACE_NOT_FOUND = 26
_NAMESPACE_EXISTS = 48
_UNAUTHORIZED = 13
_AUTHENTICATION_FAILED = 18
_INDEX_CONFLICT_CODES = frozenset({85, 86})  # IndexOptionsConflict, IndexKeySpecsConflict
_DUPLICATE_KEY = 11000
_BSON_OBJECT_TOO_LARGE = 10334
_UNKNOWN_COMMIT = "UnknownTransactionCommitResult"
_SETUP_TIMEOUT = (
    "setup() ran out of time, most likely building an index on a large collection; the server may still be "
    "building it: run setup() again, with a larger timeout_ms if it keeps running out of time"
)

# `claim_outbox` reads at most `max(limit * _CLAIM_SCAN_FACTOR, _CLAIM_SCAN_MIN)` of the oldest entries to find
# `limit` ready ones, so one claim costs the same however long the backlog is.
_CLAIM_SCAN_FACTOR = 10
_CLAIM_SCAN_MIN = 100

AGGREGATES = "aggregates"
FRAMES = "frames"
OP_RECORDS = "op_records"
OUTBOX = "outbox"

_INDEXES: dict[str, list[IndexModel]] = {
    AGGREGATES: [],
    FRAMES: [
        IndexModel(
            [("aggregate_id", ASCENDING), ("version", ASCENDING), ("seq", ASCENDING)],
            unique=True,
            name="frames_position",
        ),
        IndexModel([("aggregate_id", ASCENDING), ("item_id", ASCENDING)], name="frames_by_item"),
    ],
    OP_RECORDS: [
        IndexModel([("key", ASCENDING), ("op_id", ASCENDING)], unique=True, name="op_records_key"),
        IndexModel([("expires_at", ASCENDING)], name="op_records_expiry"),
    ],
    OUTBOX: [IndexModel([("created_at", ASCENDING), ("_id", ASCENDING)], name="outbox_order")],
}
OUTBOX_ORDER = "outbox_order"

# The listing index is created by `setup()` but not part of `_REQUIRED_INDEXES`: a database set up by an earlier
# release still opens and works, and only listing asks for the index (`_check_listing_index`).
LISTING_INDEX = "aggregates_by_owner"
_LISTING_INDEXES: dict[str, list[IndexModel]] = {
    AGGREGATES: [
        IndexModel(
            [("owner_id", ASCENDING), ("updated_at", DESCENDING), ("_id", DESCENDING)],
            name=LISTING_INDEX,
        )
    ]
}


def _definition(index: Mapping[str, Any]) -> tuple[list[tuple[str, Any]], bool]:
    """What makes an index the one the store needs: its keys in order, and whether it is unique."""
    return list(index["key"].items()), bool(index.get("unique", False))


_REQUIRED_INDEXES = {
    name: {i.document["name"]: _definition(i.document) for i in models} for name, models in _INDEXES.items()
}


class MongoStoreError(Exception):
    """Base of the errors this adapter names. None of their messages carries connection details."""


class MongoConnectionError(MongoStoreError):
    """The server could not be reached or refused the handshake. The message has the underlying exception's type
    name only, because a driver's own message can contain the host and user."""


class MongoSetupTimeoutError(MongoStoreError):
    """`setup()` ran out of time after the server had answered, most likely building an index on a large
    collection (`outbox_order` on a big outbox). It is not a connection failure. The build may still be running
    in the server: run `setup()` again (it is repeatable), with a larger `MongoSettings.timeout_ms` if it keeps
    running out of time."""


class MongoTransactionsUnsupportedError(MongoStoreError):
    """The server is a standalone `mongod` (or older than 4.2): it cannot run the commit transaction. Use a
    replica set (a single-node one is enough) or a sharded cluster."""


class MongoNotSetUpError(MongoStoreError):
    """The collections or unique indexes are missing. Run `await MongoStore.setup()` once (it is repeatable)."""


class MongoIndexConflictError(MongoNotSetUpError):
    """An index the store needs exists under the same name but with a different definition (not unique, or other
    keys), so `setup()` cannot create it and will not drop data to fix it. Drop that index (or the collection, if
    it is empty) and run `setup()` again."""


class MongoConfigurationError(MongoStoreError):
    """The connection string or an option is malformed. The message never echoes it."""


class MongoAuthorizationError(MongoStoreError):
    """The login was refused (wrong credentials) or is not allowed this operation on this database (it needs
    `readWrite`, which includes `listIndexes`, `createCollection` and `createIndex` for `setup()`)."""


class MongoCommitUnknownError(MongoStoreError):
    """The connection or the deadline failed while the transaction was committing, so the commit may or may not
    have been applied. Do not assume either: read the aggregate (or replay the same `op_id`, which is refused if
    the first attempt landed) before writing again. If it did not land, the server may hold the abandoned
    transaction's locks until it expires (`transactionLifetimeLimitSeconds`, 60 s by default), so a replay in
    that window can run out of time (`MongoConnectionError`) and is worth repeating."""


class MongoOperationError(MongoStoreError):
    """The server refused an operation after startup. The message has the driver exception's type name and the
    server's error code only."""


class MongoDocumentTooLargeError(MongoStoreError):
    """A document in the commit is over MongoDB's size limit (16 MiB). The transaction was aborted, so nothing
    from that commit was written."""


class InvalidStoreKeyError(MongoStoreError, TypeError):
    """An identifier that must be a string was something else (a dict that could act as a query operator, for
    one). Refused before any query is built."""


class MongoSettings(BaseModel):
    """Where and how to connect. `uri` is a `SecretStr`: its repr, `str()` and `model_dump()` are masked."""

    model_config = ConfigDict(frozen=True)

    uri: SecretStr
    database: str = Field(min_length=1)
    timeout_ms: int = Field(default=10_000, gt=0, description="Deadline for every driver call, as `timeoutMS`.")
    max_pool_size: int = Field(
        default=10,
        gt=0,
        description="Most connections one client keeps, as `maxPoolSize` (it wins over the URI). The server is shared.",
    )

    @classmethod
    def from_env(
        cls, environ: Mapping[str, str] | None = None, *, prefix: str = "DOMAIN_STATE_MONGO_"
    ) -> MongoSettings:
        """Read `<prefix>URI`, `<prefix>DATABASE` and optionally `<prefix>TIMEOUT_MS` and `<prefix>MAX_POOL_SIZE`. A
        missing required variable raises `KeyError` naming the variable (never a value)."""
        env = os.environ if environ is None else environ
        values: dict[str, Any] = {"uri": env[f"{prefix}URI"], "database": env[f"{prefix}DATABASE"]}
        if f"{prefix}TIMEOUT_MS" in env:
            values["timeout_ms"] = int(env[f"{prefix}TIMEOUT_MS"])
        if f"{prefix}MAX_POOL_SIZE" in env:
            values["max_pool_size"] = int(env[f"{prefix}MAX_POOL_SIZE"])
        return cls(**values)


def _ts(value: datetime) -> str:
    """Fixed-width UTC text: sorts as time and keeps microseconds (same shape as `SqliteStore`)."""
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f+00:00")


def _opt_ts(value: datetime | None) -> str | None:
    return None if value is None else _ts(value)


def _dump(value: Any) -> str:
    """JSON text of `value`. Compact UTF-8 when it encodes; ASCII escapes when a lone surrogate would not."""
    text = json.dumps(value, ensure_ascii=False)
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return json.dumps(value, ensure_ascii=True)
    return text


def _text(name: str, value: object) -> str:
    if type(value) is not str:
        raise InvalidStoreKeyError(f"{name} must be a str, got {type(value).__name__}")
    return value


def _too_large() -> MongoDocumentTooLargeError:
    return MongoDocumentTooLargeError(
        "a document in this commit is over MongoDB's size limit; the commit was aborted and nothing was written"
    )


def _translate(exc: PyMongoError) -> MongoStoreError:
    """The named error for a driver error, built from the exception's type name and the server's error code only
    (a driver message can carry host, port or user). A label the server or driver put on the error comes first:
    `UnknownTransactionCommitResult` means the commit may have landed."""
    kind = type(exc).__name__
    if exc.has_error_label(_UNKNOWN_COMMIT):
        return MongoCommitUnknownError(
            f"the commit may or may not have been applied ({kind}): read the aggregate or replay the same op_id "
            "before writing again"
        )
    code = exc.code if isinstance(exc, OperationFailure) else None
    if code in (_UNAUTHORIZED, _AUTHENTICATION_FAILED):
        return MongoAuthorizationError(
            f"the MongoDB login was refused or is not allowed this operation (code {code}): check the credentials, "
            "the user's roles and the database name"
        )
    if code == _BSON_OBJECT_TOO_LARGE:
        return _too_large()
    if isinstance(exc, ConnectionFailure) or exc.timeout:
        return MongoConnectionError(f"MongoDB did not answer in time or the connection failed ({kind})")
    return MongoOperationError(f"MongoDB refused the operation ({kind}, code {code})")


def _is_duplicate_key(exc: PyMongoError) -> bool:
    """A write refused by a unique index. Left as the driver's own error: it is a caller bug (the same frame
    twice), not an outage."""
    if isinstance(exc, DuplicateKeyError):
        return True
    if isinstance(exc, BulkWriteError):
        write_errors = exc.details.get("writeErrors", [])
        return bool(write_errors) and all(e.get("code") == _DUPLICATE_KEY for e in write_errors)
    return False


def _mapped[**P, R](method: Callable[P, Awaitable[R]]) -> Callable[P, Awaitable[R]]:
    """Re-raise a driver error from a public method as the named `MongoStoreError` it stands for (`_translate`),
    with neither cause nor context, so host and port never reach the caller. Cancellation is not a driver error and
    passes through untouched."""

    @functools.wraps(method)
    async def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        try:
            return await method(*args, **kwargs)
        except PyMongoError as exc:
            if _is_duplicate_key(exc):
                raise
            named = _translate(exc)
        # Raised here, outside the `except`, so the driver error is neither the cause nor the context: `raise ...
        # from None` alone would leave it in `__context__`, with its host and port.
        raise named

    return wrapper


async def ensure_indexes(db: Any) -> None:
    """Create the store's collections and indexes in `db` (an `AsyncDatabase`) when missing. Repeatable: an
    existing collection or index with the same definition is left alone. An index that exists under the same name
    with another definition raises `MongoIndexConflictError`, and nothing is dropped."""
    existing = set(await db.list_collection_names())
    for name, models in _INDEXES.items():
        if name not in existing:
            try:
                await db.create_collection(name)
            except OperationFailure as exc:
                if exc.code != _NAMESPACE_EXISTS:  # another process created it first
                    raise
        for model in [*models, *_LISTING_INDEXES.get(name, [])]:
            conflict = False
            try:
                await db[name].create_indexes([model])
            except OperationFailure as exc:
                if exc.code not in _INDEX_CONFLICT_CODES:
                    raise
                conflict = True
            if conflict:
                raise MongoIndexConflictError(
                    f"index {model.document['name']!r} on {name!r} exists with a different definition: drop it "
                    "and run MongoStore.setup() again"
                )


class _CreateRace(Exception):
    """Inside the commit transaction: the aggregate was created by someone else between the read and the insert.
    The transaction cannot read after this, so `commit` reads the version outside it."""


class MongoStore:
    """`settings` says where to connect. The client is opened lazily on first use (or `await store.open()` to
    fail fast), so the constructor is synchronous."""

    def __init__(self, settings: MongoSettings) -> None:
        self._settings = settings
        self._client: AsyncMongoClient | None = None
        self._listing_ready = False
        self._opening = asyncio.Lock()
        self._before_commit: list[Callable[[], Awaitable[object]]] = []
        self._in_hook = False

    def __repr__(self) -> str:
        return f"MongoStore(database={self._settings.database!r})"

    async def open(self) -> AsyncMongoClient:
        """Connect and check the server and the setup. Called by every operation; call it early to fail fast.
        Raises `MongoConnectionError`, `MongoTransactionsUnsupportedError` or `MongoNotSetUpError`."""
        if self._client is not None:
            return self._client
        async with self._opening:
            if self._client is None:
                client = self._new_client("domain-state")
                try:
                    await self._check(client)
                except BaseException:
                    await client.close()
                    raise
                self._client = client
        return self._client

    async def setup(self) -> None:
        """Create collections and indexes. Explicit and repeatable; run it from a deploy step or a test fixture,
        then `open()` accepts the database."""
        client = self._new_client("domain-state-setup")
        failure: MongoStoreError | None = None
        try:
            await self._hello(client)
            try:
                await ensure_indexes(client[self._settings.database])
            except PyMongoError as exc:
                failure = MongoSetupTimeoutError(_SETUP_TIMEOUT) if exc.timeout else _translate(exc)
        finally:
            await client.close()
        if failure is not None:
            raise failure

    async def close(self) -> None:
        if self._client is not None:
            client, self._client = self._client, None
            await client.close()

    # --- startup checks ---------------------------------------------------------------------------

    def _new_client(self, appname: str) -> AsyncMongoClient:
        """The client, with the settings that must hold whatever the URI says: majority writes (a commit the
        caller treats as replayable must survive a failover), primary reads, a bounded pool and a deadline."""
        try:
            return AsyncMongoClient(
                self._settings.uri.get_secret_value(),
                timeoutMS=self._settings.timeout_ms,
                serverSelectionTimeoutMS=self._settings.timeout_ms,
                maxPoolSize=self._settings.max_pool_size,
                w="majority",
                readPreference="primary",
                appname=appname,
            )
        except (ConfigurationError, ValueError):
            pass
        raise MongoConfigurationError("the MongoDB connection string or an option is malformed")

    @staticmethod
    async def _hello(client: AsyncMongoClient) -> dict[str, Any]:
        try:
            return await client.admin.command("hello")
        except PyMongoError as exc:
            named = _translate(exc)
        raise named

    async def _check(self, client: AsyncMongoClient) -> None:
        hello = await self._hello(client)
        in_replica_set = "setName" in hello
        behind_mongos = hello.get("msg") == "isdbgrid"
        if not (in_replica_set or behind_mongos) or hello.get("maxWireVersion", 0) < _MIN_WIRE_VERSION:
            raise MongoTransactionsUnsupportedError(
                "the MongoDB server cannot run transactions: use a replica set (a single node is enough) or a "
                "sharded cluster, MongoDB 4.2 or newer"
            )
        db = client[self._settings.database]
        try:
            for name, wanted in _REQUIRED_INDEXES.items():
                try:
                    have = {i["name"]: i async for i in await db[name].list_indexes()}
                except OperationFailure as exc:
                    if exc.code != _NAMESPACE_NOT_FOUND:
                        raise
                    have = {}
                if not have:
                    raise MongoNotSetUpError(f"collection {name!r} is missing: run MongoStore.setup()")
                if missing := sorted(set(wanted) - set(have)):
                    raise MongoNotSetUpError(f"collection {name!r} lacks indexes {missing}: run MongoStore.setup()")
                for index, definition in wanted.items():
                    if _definition(have[index]) != definition:
                        raise MongoNotSetUpError(
                            f"index {index!r} on {name!r} is not as required (same keys in the same order, "
                            "unique where the store needs it): drop it and run MongoStore.setup()"
                        )
            return
        except PyMongoError as exc:
            named = _translate(exc)
        raise named

    # --- Store port -------------------------------------------------------------------------------

    @_mapped
    async def load(self, aggregate_id: str) -> StoredAggregate | None:
        _text("aggregate_id", aggregate_id)
        doc = await (await self._col(AGGREGATES)).find_one({"_id": aggregate_id})
        if doc is None:
            return None
        return StoredAggregate(
            type=doc["type"],
            id=aggregate_id,
            scope_id=doc["scope_id"],
            version=doc["version"],
            state=json.loads(doc["state"]),
        )

    @_mapped
    async def commit(self, commit: Commit) -> None:
        _text("aggregate_id", commit.aggregate_id)
        if self._before_commit and not self._in_hook:
            self._in_hook = True
            try:
                await self._before_commit.pop(0)()
            finally:
                self._in_hook = False
        try:
            await self._transaction(lambda session: self._commit(session, commit))
            return
        except DocumentTooLarge:
            too_large = True
        except _CreateRace:
            too_large = False
        # Outside the `except`, so the driver error (or `_CreateRace`) is not left in `__context__`.
        if too_large:
            raise _too_large()
        doc = await (await self._col(AGGREGATES)).find_one({"_id": commit.aggregate_id})
        current_version = None if doc is None else doc["version"]
        raise VersionConflictError(
            f"aggregate {commit.aggregate_id} is at version {current_version}, expected none",
            current_version=current_version,
        )

    @_mapped
    async def list_owned(
        self, owner_id: str, types: Sequence[str], *, limit: int, after: ListPosition | None = None
    ) -> list[ListedAggregate]:
        owner = _text("owner_id", owner_id)
        kinds = [_text("type", t) for t in types]
        if not kinds:
            return []
        await self._check_listing_index()
        query: dict[str, Any] = {
            "owner_id": owner,
            "type": {"$in": kinds},
            "created_at": {"$ne": None},
            "updated_at": {"$ne": None},
        }
        if after is not None:
            stamp = _ts(after.updated_at)
            query["$or"] = [
                {"updated_at": {"$lt": stamp}},
                {"updated_at": stamp, "_id": {"$lt": _text("id", after.id)}},
            ]
        cursor = (await self._col(AGGREGATES)).find(query).sort([("updated_at", -1), ("_id", -1)]).limit(limit)
        return [
            ListedAggregate(
                id=doc["_id"],
                type=doc["type"],
                scope_id=doc["scope_id"],
                version=doc["version"],
                state=json.loads(doc["state"]),
                created_at=datetime.fromisoformat(doc["created_at"]),
                updated_at=datetime.fromisoformat(doc["updated_at"]),
            )
            async for doc in cursor
        ]

    @_mapped
    async def backfill_listing(self) -> ListingBackfill:
        await self._check_listing_index()
        return await run_backfill(self)

    @_mapped
    async def unplaced_ids(self, after_id: str, limit: int) -> list[str]:
        query = {"owner_id": None, "listing_checked": None, "_id": {"$gt": _text("after_id", after_id)}}
        found = (await self._col(AGGREGATES)).find(query, {"_id": 1}).sort("_id", 1).limit(int(limit))
        return [doc["_id"] async for doc in found]

    @_mapped
    async def edge_frames(self, aggregate_id: str) -> tuple[Frame | None, Frame | None]:
        frames = await self._col(FRAMES)
        edges = []
        for direction in (1, -1):
            doc = await frames.find_one(
                {"aggregate_id": _text("aggregate_id", aggregate_id)}, sort=[("version", direction), ("seq", direction)]
            )
            edges.append(None if doc is None else self._decode([doc])[0])
        return edges[0], edges[1]

    @_mapped
    async def place(self, aggregate_id: str, fields: tuple[str, datetime, datetime] | None) -> bool:
        aggregates = await self._col(AGGREGATES)
        unplaced = {"_id": _text("aggregate_id", aggregate_id), "owner_id": None, "listing_checked": None}
        if fields is None:
            result = await aggregates.update_one(unplaced, {"$set": {"listing_checked": True}})
            return result.modified_count == 1
        owner, created, last = fields
        # updated_at first, so a crash between the two writes is repaired by the next run (the row is still
        # un-owned and is picked up again).
        await aggregates.update_one({"_id": aggregate_id, "updated_at": None}, {"$set": {"updated_at": _ts(last)}})
        result = await aggregates.update_one(unplaced, {"$set": {"owner_id": owner, "created_at": _ts(created)}})
        return result.modified_count == 1

    @_mapped
    async def get_op_record(self, key: str, op_id: str, now: datetime) -> OpRecord | None:
        query = {"key": _text("key", key), "op_id": _text("op_id", op_id)}
        doc = await (await self._col(OP_RECORDS)).find_one(query)
        if doc is None or doc["expires_at"] <= _ts(now):
            return None
        return OpRecord(
            key=key,
            op_id=op_id,
            fingerprint=doc["fingerprint"],
            result=json.loads(doc["result"]),
            expires_at=datetime.fromisoformat(doc["expires_at"]),
            created_at=None if doc["created_at"] is None else datetime.fromisoformat(doc["created_at"]),
        )

    @_mapped
    async def read_frames(self, aggregate_id: str, since_version: int) -> list[Frame] | None:
        _text("aggregate_id", aggregate_id)
        since = int(since_version)

        async def read(session: AsyncClientSession) -> tuple[list[dict[str, Any]], int | None]:
            frames = (
                await (await self._col(FRAMES))
                .find({"aggregate_id": aggregate_id, "version": {"$gt": since}}, session=session)
                .sort([("version", 1), ("seq", 1)])
                .to_list()
            )
            head = await (await self._col(AGGREGATES)).find_one({"_id": aggregate_id}, session=session)
            return frames, None if head is None else head["version"]

        docs, head = await self._transaction(read)
        frames = self._decode(docs)
        head_version = head if head is not None else since
        first = frames[0].version if frames else None
        if (first is None and head_version > since) or (first is not None and first > since + 1):
            return None
        return frames

    @_mapped
    async def history(self, aggregate_id: str, item_id: str | None = None) -> list[Frame]:
        query: dict[str, Any] = {"aggregate_id": _text("aggregate_id", aggregate_id)}
        if item_id is not None:
            query["item_id"] = _text("item_id", item_id)
        docs = await (await self._col(FRAMES)).find(query).sort([("version", 1), ("seq", 1)]).to_list()
        return self._decode(docs)

    # --- OutboxStore port -------------------------------------------------------------------------

    @_mapped
    async def claim_outbox(
        self, now: datetime, *, limit: int = 100, lease: timedelta = timedelta(minutes=5)
    ) -> list[OutboxEntry]:
        if limit <= 0:
            return []
        until = now + lease

        async def claim(session: AsyncClientSession) -> list[OutboxEntry]:
            col = await self._col(OUTBOX)
            # Walk the oldest entries in index order (no sort stage), at most one window of them, and take the
            # first `limit` that are ready. Entries further back wait until the leased ones ahead of them are
            # done or their leases lapse.
            window = max(limit * _CLAIM_SCAN_FACTOR, _CLAIM_SCAN_MIN)
            oldest = (
                await col.find({}, projection={"claimed_until": 1}, session=session)
                .sort([("created_at", 1), ("_id", 1)])
                .hint(OUTBOX_ORDER)
                .limit(window)
                .to_list()
            )
            now_text = _ts(now)
            ids = [h["_id"] for h in oldest if h["claimed_until"] is None or h["claimed_until"] <= now_text][:limit]
            if not ids:
                return []
            position = {entry_id: i for i, entry_id in enumerate(ids)}
            docs = sorted(
                await col.find({"_id": {"$in": ids}}, session=session).to_list(), key=lambda d: position[d["_id"]]
            )
            await col.update_many(
                {"_id": {"$in": ids}},
                {"$set": {"claimed_until": _ts(until)}, "$inc": {"attempts": 1}},
                session=session,
            )
            return [
                OutboxEntry(
                    id=d["_id"],
                    topic=d["topic"],
                    key=d["key"],
                    aggregate_id=d["aggregate_id"],
                    version=d["version"],
                    payload=json.loads(d["payload"]),
                    created_at=datetime.fromisoformat(d["created_at"]),
                    attempts=d["attempts"] + 1,
                    claimed_until=until,
                )
                for d in docs
            ]

        return await self._transaction(claim)

    @_mapped
    async def mark_outbox_done(self, entry_ids: list[str]) -> None:
        ids = [_text("entry id", i) for i in entry_ids]
        if ids:
            await (await self._col(OUTBOX)).delete_many({"_id": {"$in": ids}})

    # --- retention --------------------------------------------------------------------------------

    @_mapped
    async def compact(self, aggregate_id: str, through_version: int) -> None:
        """Drop frames with version <= through_version, as a retention job would. `read_frames` then answers
        None for any `since_version` below the new floor."""
        query = {"aggregate_id": _text("aggregate_id", aggregate_id), "version": {"$lte": int(through_version)}}
        await (await self._col(FRAMES)).delete_many(query)

    @_mapped
    async def purge_expired_op_records(self, now: datetime) -> int:
        """Delete op records whose `expires_at` has passed; returns how many. Optional housekeeping: expired
        records are already invisible to `get_op_record` and reclaimable by `commit`."""
        result = await (await self._col(OP_RECORDS)).delete_many({"expires_at": {"$lte": _ts(now)}})
        return result.deleted_count

    # --- test hooks -------------------------------------------------------------------------------

    def run_before_next_commit(self, action: Callable[[], Awaitable[object]]) -> None:
        """Simulate another writer winning the race: `action` runs after the next commit's caller has loaded
        and applied, but before its transaction starts, so that commit's CAS loses (as `InMemoryStore`)."""
        self._before_commit.append(action)

    # --- internals --------------------------------------------------------------------------------

    async def _col(self, name: str) -> AsyncCollection:
        client = await self.open()
        return client[self._settings.database][name]

    async def _check_listing_index(self) -> None:
        """Listing needs the owner index that `setup()` makes. A database set up by an earlier release has none
        until `setup()` is run again, so this names that step instead of scanning every aggregate."""
        if self._listing_ready:
            return
        try:
            have = {i["name"]: i async for i in await (await self._col(AGGREGATES)).list_indexes()}
        except OperationFailure as exc:
            if exc.code != _NAMESPACE_NOT_FOUND:
                raise
            have = {}
        wanted = {i.document["name"]: _definition(i.document) for i in _LISTING_INDEXES[AGGREGATES]}
        if any(name not in have or _definition(have[name]) != definition for name, definition in wanted.items()):
            raise MongoNotSetUpError(
                f"index {LISTING_INDEX!r} on {AGGREGATES!r} is missing: run MongoStore.setup() once to add it "
                "(it does not touch existing data), then MongoStore.backfill_listing() for older aggregates"
            )
        self._listing_ready = True

    async def _transaction(self, body: Callable[[AsyncClientSession], Awaitable[_T]]) -> _T:
        """Run `body` in a snapshot transaction. `with_transaction` re-runs it for transient errors only, so
        `body` must keep no state of its own between runs."""
        client = await self.open()
        async with client.start_session() as session:
            # `timeoutMS` bounds each driver command, but `with_transaction` re-runs the body (and re-tries the
            # commit) for up to 120 s whatever it is. The deadline over the whole call ends those retries: one
            # commit took 69 s with `timeout_ms` of 2.5 s. A commit that was sent when the deadline passed ends as
            # an error labelled `UnknownTransactionCommitResult` (`MongoCommitUnknownError`), never as a failure.
            with call_deadline(self._settings.timeout_ms / 1000):
                return await session.with_transaction(
                    body,
                    read_concern=ReadConcern("snapshot"),
                    write_concern=WriteConcern("majority"),
                    read_preference=ReadPreference.PRIMARY,
                )

    @staticmethod
    def _decode(docs: list[dict[str, Any]]) -> list[Frame]:
        return FRAME_LIST.validate_json("[" + ",".join(d["body"] for d in docs) + "]")

    async def _commit(self, session: AsyncClientSession, c: Commit) -> None:
        if c.op_record is not None:
            await self._claim_op_record(session, c.op_record)
        await self._write_aggregate(session, c)
        if c.frames:
            await (await self._col(FRAMES)).insert_many(
                [
                    {
                        "aggregate_id": c.aggregate_id,
                        "version": f.version,
                        "seq": f.seq,
                        "item_id": getattr(f, "item_id", None),
                        "body": f.model_dump_json(),
                    }
                    for f in c.frames
                ],
                session=session,
            )
        if c.outbox:
            await (await self._col(OUTBOX)).insert_many(
                [
                    {
                        "_id": _text("entry id", e.id),
                        "topic": e.topic,
                        "key": e.key,
                        "aggregate_id": e.aggregate_id,
                        "version": e.version,
                        "payload": _dump(e.payload),
                        "created_at": _ts(e.created_at),
                        "attempts": e.attempts,
                        "claimed_until": _opt_ts(e.claimed_until),
                    }
                    for e in c.outbox
                ],
                session=session,
            )

    async def _claim_op_record(self, session: AsyncClientSession, r: OpRecord) -> None:
        """D8, checked before the CAS: the unique `(key, op_id)` index is the uniqueness check. A held record is
        replaced only when it had expired by the time this one was made; a live record (or a new record without
        `created_at`) refuses the commit with `OpRecordTakenError`."""
        col = await self._col(OP_RECORDS)
        key, op_id = _text("key", r.key), _text("op_id", r.op_id)
        doc = {
            "key": key,
            "op_id": op_id,
            "fingerprint": r.fingerprint,
            "result": _dump(r.result),
            "expires_at": _ts(r.expires_at),
            "created_at": _opt_ts(r.created_at),
        }
        held = await col.find_one({"key": key, "op_id": op_id}, session=session)
        taken = OpRecordTakenError(f"op_id {op_id} is already recorded under {key}")
        if held is None:
            try:
                await col.insert_one(doc, session=session)
                return
            except DuplicateKeyError:
                pass
            raise taken
        elif r.created_at is not None and held["expires_at"] <= _ts(r.created_at):
            await col.replace_one({"_id": held["_id"]}, doc, session=session)
        else:
            raise taken

    async def _write_aggregate(self, session: AsyncClientSession, c: Commit) -> None:
        col = await self._col(AGGREGATES)
        doc = {
            "type": c.aggregate_type,
            "scope_id": c.scope_id,
            "version": c.new_version,
            "state": _dump(c.state),
        }
        if c.at is not None:  # a commit with no time leaves updated_at where it was
            doc["updated_at"] = _ts(c.at)
        if c.expected_version is None:
            if await col.find_one({"_id": c.aggregate_id}, session=session) is None:
                try:
                    # owner_id and created_at are written here only; later commits $set `doc`, which has neither.
                    await col.insert_one(
                        {
                            "_id": c.aggregate_id,
                            **doc,
                            "updated_at": _opt_ts(c.at),
                            "owner_id": c.owner_id,
                            "created_at": _opt_ts(c.at),
                        },
                        session=session,
                    )
                    return
                except DuplicateKeyError:
                    pass
                raise _CreateRace
        else:
            result = await col.update_one(
                {"_id": c.aggregate_id, "version": int(c.expected_version)}, {"$set": doc}, session=session
            )
            if result.matched_count == 1:
                return
        current = await col.find_one({"_id": c.aggregate_id}, session=session)
        current_version = None if current is None else current["version"]
        raise VersionConflictError(
            f"aggregate {c.aggregate_id} is at version {current_version}, expected {c.expected_version}",
            current_version=current_version,
        )
