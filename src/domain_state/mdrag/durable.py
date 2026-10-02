"""Store-backed `MirrorLedger` and dead-letter sink: the mirror's state in the same database as the outbox.

`StoreMirrorLedger(store)` and `StoreDeadLetters(store)` take a `SqliteStore` or a `PostgresStore`. They create
their own tables beside the store's on first use (same file, or the store's schema), prefixed `ds_` so they
cannot collide with a host's tables:

- `ds_mirror_ledger`: per key, what was last delivered (`document_uid`, `action`, `version`);
- `ds_mirror_intents`: per `(key, version, action)`, a delivery in flight, committed before the mdrag call and
  cleared by the write that records its outcome (an upsert's row keeps its request, to post it again);
- `ds_mirror_locks`: per key, the lease (`owner`, fencing `token`, `expires_at`);
- `ds_dead_letters`: entries no retry can deliver, kept whole.

A host that restarts builds new ones over the same database and loses nothing.

Mutual exclusion (`exclusive(key)`) is the same model on both backends: a lease row with a fencing token.

- Acquiring takes the key's row when it is free or expired, bumping its `token` (one short transaction). A worker
  of this process queues on an in-process lock first, so only one of them polls the database.
- While the block runs, a heartbeat renews the lease every `lease_seconds / 3`. No connection or transaction is
  held across the block, so the mdrag call never pins a pool connection.
- Every write (`intend`, `put`, `abandon`) is fenced: in one transaction it checks that the lease row still names this
  holder's owner and token and has not expired (locking that row, on Postgres), then writes. A holder that stalled
  past its lease gets `MirrorLeaseLostError` and writes nothing, since another worker may hold the key by then.
- Releasing expires the row (it keeps its token, so tokens only grow). A worker that dies holding a lease frees
  the key when `lease_seconds` passes. Acquiring is cancel-safe: if the waiter is cancelled while its attempt is
  in flight in the database, the attempt is allowed to finish and is released.

Time is the database's: `clock_timestamp()` on Postgres, the host clock on SQLite (one file, one host).

`put` commits before it returns, but not in the transaction that acknowledges the outbox entry: the relay
acknowledges after the handler returns. A crash between the two replays the entry, and the ledger (same version,
same action) drops it without calling mdrag.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime
from typing import Any, Protocol

from domain_state.mdrag.errors import (
    CorruptMirrorRecordError,
    MdragError,
    MirrorLeaseLostError,
    UnsupportedLedgerStoreError,
)
from domain_state.mdrag.mirror import Action, DeadLetter, MirrorIntent, MirrorLease, MirrorRecord
from domain_state.ports import OutboxEntry

_log = logging.getLogger(__name__)

_POLL_FIRST, _POLL_MAX = 0.02, 0.25  # seconds between attempts on a key another worker holds


class _Backend(Protocol):
    """The database half of the ledger: lease primitives, fenced writes, plain reads."""

    async def acquire(self, key: str, owner: str, lease_seconds: float) -> int | None: ...
    async def renew(self, key: str, owner: str, token: int, lease_seconds: float) -> bool: ...
    async def release(self, key: str, owner: str, token: int) -> None: ...
    async def get(self, key: str) -> MirrorRecord | None: ...
    async def put(self, key: str, owner: str, token: int, record: MirrorRecord) -> bool: ...
    async def intend(self, key: str, owner: str, token: int, intent: MirrorIntent) -> bool: ...
    async def pending_upsert(self, key: str, before_version: int) -> MirrorIntent | None: ...
    async def abandon(self, key: str, owner: str, token: int, intent: MirrorIntent) -> bool: ...
    async def bury(self, entry: OutboxEntry, error: MdragError) -> None: ...
    async def buried(self) -> list[tuple[DeadLetter, int]]: ...
    async def exhume(self, entry_id: str, dead_count: int) -> None: ...


def _backend_for(store: Any) -> _Backend:
    from domain_state.stores.sqlite import SqliteStore

    if isinstance(store, SqliteStore):
        return _SqliteBackend(store)
    if callable(getattr(store, "open", None)) and hasattr(store, "claim_outbox"):  # PostgresStore, without asyncpg
        return _PostgresBackend(store)
    raise UnsupportedLedgerStoreError(
        f"{type(store).__name__} has no durable mirror tables; use SqliteStore or PostgresStore"
    )


class StoreMirrorLedger:
    """A `MirrorLedger` over a `SqliteStore` or `PostgresStore`. See the module docstring for the lease.

    `lease_seconds` bounds how long a key stays blocked after its holder dies; a live holder renews it.
    `exclusive` is not reentrant: a task already holding a key that enters `exclusive(key)` again waits for itself."""

    def __init__(self, store: Any, *, lease_seconds: float = 30.0) -> None:
        self._backend = _backend_for(store)
        self._lease = lease_seconds
        self._local: dict[str, tuple[asyncio.Lock, int]] = {}

    @asynccontextmanager
    async def exclusive(self, key: str) -> AsyncIterator[MirrorLease]:
        async with self._queue(key):
            owner = uuid.uuid4().hex
            token = await self._acquire(key, owner)
            lease = _StoreLease(self._backend, key, owner, token)
            heartbeat = asyncio.create_task(self._heartbeat(lease))
            try:
                yield lease
            except BaseException as error:
                await self._close(lease, heartbeat, failed=error)
                raise
            await self._close(lease, heartbeat, failed=None)

    async def get(self, key: str) -> MirrorRecord | None:
        return await self._backend.get(key)

    async def _close(self, lease: _StoreLease, heartbeat: asyncio.Task[None], *, failed: BaseException | None) -> None:
        """Stop renewing and release. Release comes first, shielded, so a cancel arriving here cannot leave the key
        leased (a renewal still in flight cannot revive it: renewing needs an unexpired row). If the block already
        failed, a failed release is noted on that error instead of replacing it; the lease then expires by itself."""
        lease.held = False
        heartbeat.cancel()
        try:
            await asyncio.shield(self._backend.release(lease.key, lease.owner, lease.token))
        except Exception as release_error:
            if failed is None:
                raise
            failed.add_note(
                f"releasing the lease on mirror key {lease.key!r} also failed ({type(release_error).__name__}); "
                f"it expires after lease_seconds"
            )
        await asyncio.gather(heartbeat, return_exceptions=True)  # its errors, if any, are on the lease

    @asynccontextmanager
    async def _queue(self, key: str) -> AsyncIterator[None]:
        """Workers of this process wait on a lock per key, so only the front one polls the database."""
        lock, users = self._local.get(key) or (asyncio.Lock(), 0)
        self._local[key] = (lock, users + 1)
        try:
            async with lock:
                yield
        finally:
            lock, users = self._local[key]
            if users == 1:
                del self._local[key]
            else:
                self._local[key] = (lock, users - 1)

    async def _acquire(self, key: str, owner: str) -> int:
        delay = _POLL_FIRST
        while True:
            attempt = asyncio.ensure_future(self._backend.acquire(key, owner, self._lease))
            try:
                token = await asyncio.shield(attempt)
            except asyncio.CancelledError:
                # The attempt is already in the database (a worker thread, or the server) and may still take the
                # lease after this waiter is gone: let it finish, then release whatever it took.
                # If that release fails too, the lease expires after lease_seconds; the waiter's cancellation, not
                # the cleanup's error, is what propagates.
                cleanup = asyncio.ensure_future(self._release_if_taken(attempt, key, owner))
                await asyncio.gather(asyncio.shield(cleanup), return_exceptions=True)
                raise
            if token is not None:
                return token
            await asyncio.sleep(delay)
            delay = min(delay * 2, _POLL_MAX)

    async def _release_if_taken(self, attempt: asyncio.Future[int | None], key: str, owner: str) -> None:
        token = await attempt
        if token is not None:
            await self._backend.release(key, owner, token)

    async def _heartbeat(self, lease: _StoreLease) -> None:
        """Renew the lease while the block runs, until a renewal finds it lost (expired or taken over). A renewal
        that fails (a database blip) is logged as a warning and retried on the next beat; the last failure is also
        kept on the lease, and a write that then finds the lease lost raises `MirrorLeaseLostError` chained to it.
        It catches `Exception` because the database errors differ per backend (sqlite3, asyncpg, OSError); a
        programming error surfaces the same way, in the log and on the lease."""
        while True:
            await asyncio.sleep(self._lease / 3)
            try:
                if not await self._backend.renew(lease.key, lease.owner, lease.token, self._lease):
                    return
            except Exception as error:  # noqa: BLE001  (logged, kept on the lease, raised from its next failed write)
                lease.heartbeat_error = error
                _log.warning(
                    "renewing the lease on mirror key %r failed (%s); retrying in %.1fs",
                    lease.key,
                    type(error).__name__,
                    self._lease / 3,
                )


class _StoreLease:
    """The `MirrorLease` that `StoreMirrorLedger.exclusive` yields: every write is fenced on owner and token."""

    def __init__(self, backend: _Backend, key: str, owner: str, token: int) -> None:
        self._backend = backend
        self.key = key
        self.owner = owner
        self.token = token
        self.held = True
        self.heartbeat_error: Exception | None = None

    async def get(self) -> MirrorRecord | None:
        return await self._backend.get(self.key)

    async def intend(self, intent: MirrorIntent) -> None:
        if not self.held or not await self._backend.intend(self.key, self.owner, self.token, intent):
            raise self._lost()

    async def put(self, record: MirrorRecord) -> None:
        if not self.held or not await self._backend.put(self.key, self.owner, self.token, record):
            raise self._lost()

    async def pending_upsert(self, before_version: int) -> MirrorIntent | None:
        return await self._backend.pending_upsert(self.key, before_version)

    async def abandon(self, intent: MirrorIntent) -> None:
        if not self.held or not await self._backend.abandon(self.key, self.owner, self.token, intent):
            raise self._lost()

    def _lost(self) -> MirrorLeaseLostError:
        why = "its exclusive block has exited" if not self.held else "the lease expired or was taken over"
        error = MirrorLeaseLostError(f"mirror key {self.key!r}: lease token {self.token} no longer held ({why})")
        error.__cause__ = self.heartbeat_error
        return error


class StoreDeadLetters:
    """A durable `DeadLetterSink`: calling it records the entry whole. `letters()` lists them, `replay(handler)`
    hands them back to a handler and removes each one that was delivered (or was dead-lettered afresh, which
    keeps its new row)."""

    def __init__(self, store: Any) -> None:
        self._backend = _backend_for(store)

    async def __call__(self, entry: OutboxEntry, error: MdragError) -> None:
        await self._backend.bury(entry, error)

    async def letters(self) -> list[DeadLetter]:
        return [letter for letter, _count in await self._backend.buried()]

    async def replay(self, handler: Any) -> int:
        """Replay every dead letter through `handler`; returns how many are left. A transient failure raises,
        leaving that letter and the rest for a later call."""
        for letter, count in await self._backend.buried():
            await handler.handle(letter.entry)
            await self._backend.exhume(letter.entry.id, count)  # no-op if handle() dead-lettered it again
        return len(await self._backend.buried())


def _action(value: str) -> Action:
    if value in ("upsert", "withdraw"):
        return value  # type: ignore[return-value]
    raise CorruptMirrorRecordError(f"mirror ledger holds an unknown action {value!r}")


def _dead_letter(r: Any, payload: Any, created_at: datetime, claimed_until: datetime | None) -> tuple[DeadLetter, int]:
    entry = OutboxEntry(
        id=r[0],
        topic=r[1],
        key=r[2],
        aggregate_id=r[3],
        version=r[4],
        payload=json.loads(payload),
        created_at=created_at,
        attempts=r[7],
        claimed_until=claimed_until,
    )
    return DeadLetter(entry, r[9], r[10]), r[11]


_DEAD_LETTER_COLUMNS = (
    "entry_id, topic, key, aggregate_id, version, payload, created_at, attempts, claimed_until, error_type, message, "
    "dead_count"
)


# --- SQLite -------------------------------------------------------------------------------------------------

_SQLITE_DDL = """
CREATE TABLE IF NOT EXISTS ds_mirror_ledger (
    key TEXT PRIMARY KEY, document_uid TEXT,
    action TEXT NOT NULL CHECK (action IN ('upsert', 'withdraw')), version INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS ds_mirror_intents (
    key TEXT NOT NULL, version INTEGER NOT NULL, action TEXT NOT NULL CHECK (action IN ('upsert', 'withdraw')),
    request TEXT, PRIMARY KEY (key, version, action)
);
CREATE TABLE IF NOT EXISTS ds_mirror_locks (
    key TEXT PRIMARY KEY, owner TEXT NOT NULL, token INTEGER NOT NULL, expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS ds_dead_letters (
    entry_id TEXT PRIMARY KEY, topic TEXT NOT NULL, key TEXT NOT NULL, aggregate_id TEXT NOT NULL,
    version INTEGER NOT NULL, payload TEXT NOT NULL, created_at TEXT NOT NULL, attempts INTEGER NOT NULL,
    claimed_until TEXT, error_type TEXT NOT NULL, message TEXT NOT NULL, dead_count INTEGER NOT NULL
);
"""

_SQLITE_HELD = "SELECT 1 FROM ds_mirror_locks WHERE key = ? AND owner = ? AND token = ? AND expires_at > ?"


@contextmanager
def _immediate(conn: sqlite3.Connection) -> Iterator[None]:
    """One write transaction, taken up front so it cannot deadlock upgrading a read lock."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:  # also when COMMIT itself failed: never leave the shared connection mid-transaction
            conn.execute("ROLLBACK")
        raise


class _SqliteBackend:
    def __init__(self, store: Any) -> None:
        self._store = store
        self._ready = False

    async def _call(self, fn: Any) -> Any:
        if not self._ready:
            await self._store.run_with_connection(lambda conn: conn.executescript(_SQLITE_DDL))
            self._ready = True
        return await self._store.run_with_connection(fn)

    async def acquire(self, key: str, owner: str, lease_seconds: float) -> int | None:
        def run(conn: sqlite3.Connection) -> int | None:
            now = time.time()
            with _immediate(conn):
                row = conn.execute("SELECT token, expires_at FROM ds_mirror_locks WHERE key = ?", (key,)).fetchone()
                if row is not None and row[1] > now:
                    return None
                token = (row[0] if row is not None else 0) + 1
                conn.execute(
                    "INSERT INTO ds_mirror_locks (key, owner, token, expires_at) VALUES (?, ?, ?, ?) ON CONFLICT(key) "
                    "DO UPDATE SET owner = excluded.owner, token = excluded.token, expires_at = excluded.expires_at",
                    (key, owner, token, now + lease_seconds),
                )
                return token

        return await self._call(run)

    async def renew(self, key: str, owner: str, token: int, lease_seconds: float) -> bool:
        def run(conn: sqlite3.Connection) -> bool:
            now = time.time()
            return (
                conn.execute(
                    "UPDATE ds_mirror_locks SET expires_at = ? "
                    "WHERE key = ? AND owner = ? AND token = ? AND expires_at > ?",
                    (now + lease_seconds, key, owner, token, now),
                ).rowcount
                == 1
            )

        return await self._call(run)

    async def release(self, key: str, owner: str, token: int) -> None:
        await self._call(
            lambda conn: conn.execute(
                "UPDATE ds_mirror_locks SET expires_at = 0 WHERE key = ? AND owner = ? AND token = ?",
                (key, owner, token),
            )
        )

    async def get(self, key: str) -> MirrorRecord | None:
        row = await self._call(
            lambda conn: conn.execute(
                "SELECT document_uid, action, version FROM ds_mirror_ledger WHERE key = ?", (key,)
            ).fetchone()
        )
        return None if row is None else MirrorRecord(row[0], _action(row[1]), row[2])

    async def put(self, key: str, owner: str, token: int, record: MirrorRecord) -> bool:
        def run(conn: sqlite3.Connection) -> bool:
            with _immediate(conn):
                if conn.execute(_SQLITE_HELD, (key, owner, token, time.time())).fetchone() is None:
                    return False
                conn.execute(
                    "INSERT INTO ds_mirror_ledger (key, document_uid, action, version) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET document_uid = excluded.document_uid, action = excluded.action, "
                    "version = excluded.version",
                    (key, record.document_uid, record.action, record.version),
                )
                conn.execute("DELETE FROM ds_mirror_intents WHERE key = ? AND version <= ?", (key, record.version))
                return True

        return await self._call(run)

    async def intend(self, key: str, owner: str, token: int, intent: MirrorIntent) -> bool:
        request = None if intent.request is None else json.dumps(intent.request)

        def run(conn: sqlite3.Connection) -> bool:
            with _immediate(conn):
                if conn.execute(_SQLITE_HELD, (key, owner, token, time.time())).fetchone() is None:
                    return False
                conn.execute(
                    "INSERT OR REPLACE INTO ds_mirror_intents (key, version, action, request) VALUES (?, ?, ?, ?)",
                    (key, intent.version, intent.action, request),
                )
                return True

        return await self._call(run)

    async def pending_upsert(self, key: str, before_version: int) -> MirrorIntent | None:
        row = await self._call(
            lambda conn: conn.execute(
                "SELECT version, request FROM ds_mirror_intents WHERE key = ? AND action = 'upsert' AND version < ? "
                "ORDER BY version DESC LIMIT 1",
                (key, before_version),
            ).fetchone()
        )
        return None if row is None else MirrorIntent("upsert", row[0], json.loads(row[1]) if row[1] else None)

    async def abandon(self, key: str, owner: str, token: int, intent: MirrorIntent) -> bool:
        def run(conn: sqlite3.Connection) -> bool:
            with _immediate(conn):
                if conn.execute(_SQLITE_HELD, (key, owner, token, time.time())).fetchone() is None:
                    return False
                conn.execute(
                    "DELETE FROM ds_mirror_intents WHERE key = ? AND version = ? AND action = ?",
                    (key, intent.version, intent.action),
                )
                return True

        return await self._call(run)

    async def bury(self, entry: OutboxEntry, error: MdragError) -> None:
        await self._call(
            lambda conn: conn.execute(
                f"INSERT INTO ds_dead_letters ({_DEAD_LETTER_COLUMNS}) VALUES (?,?,?,?,?,?,?,?,?,?,?,1) "
                "ON CONFLICT(entry_id) DO UPDATE SET error_type = excluded.error_type, message = excluded.message, "
                "dead_count = dead_count + 1",
                (
                    entry.id,
                    entry.topic,
                    entry.key,
                    entry.aggregate_id,
                    entry.version,
                    json.dumps(entry.payload),
                    entry.created_at.astimezone(UTC).isoformat(),
                    entry.attempts,
                    entry.claimed_until.astimezone(UTC).isoformat() if entry.claimed_until else None,
                    type(error).__name__,
                    str(error),
                ),
            )
        )

    async def buried(self) -> list[tuple[DeadLetter, int]]:
        rows = await self._call(
            lambda conn: conn.execute(
                f"SELECT {_DEAD_LETTER_COLUMNS} FROM ds_dead_letters ORDER BY created_at, entry_id"
            ).fetchall()
        )
        return [
            _dead_letter(r, r[5], datetime.fromisoformat(r[6]), datetime.fromisoformat(r[8]) if r[8] else None)
            for r in rows
        ]

    async def exhume(self, entry_id: str, dead_count: int) -> None:
        await self._call(
            lambda conn: conn.execute(
                "DELETE FROM ds_dead_letters WHERE entry_id = ? AND dead_count = ?", (entry_id, dead_count)
            )
        )


# --- Postgres -----------------------------------------------------------------------------------------------

_POSTGRES_DDL = """
CREATE TABLE IF NOT EXISTS ds_mirror_ledger (
    key TEXT PRIMARY KEY, document_uid TEXT,
    action TEXT NOT NULL CHECK (action IN ('upsert', 'withdraw')), version BIGINT NOT NULL
);
CREATE TABLE IF NOT EXISTS ds_mirror_intents (
    key TEXT NOT NULL, version BIGINT NOT NULL, action TEXT NOT NULL CHECK (action IN ('upsert', 'withdraw')),
    request JSONB, PRIMARY KEY (key, version, action)
);
CREATE TABLE IF NOT EXISTS ds_mirror_locks (
    key TEXT PRIMARY KEY, owner TEXT NOT NULL, token BIGINT NOT NULL, expires_at TIMESTAMPTZ NOT NULL
);
CREATE TABLE IF NOT EXISTS ds_dead_letters (
    entry_id TEXT PRIMARY KEY, topic TEXT NOT NULL, key TEXT NOT NULL, aggregate_id TEXT NOT NULL,
    version BIGINT NOT NULL, payload JSONB NOT NULL, created_at TIMESTAMPTZ NOT NULL, attempts INTEGER NOT NULL,
    claimed_until TIMESTAMPTZ, error_type TEXT NOT NULL, message TEXT NOT NULL, dead_count INTEGER NOT NULL
);
"""

_POSTGRES_DDL_LOCK = 0x64736D6C67  # pg_advisory_xact_lock key serialising concurrent creation of these tables

_POSTGRES_HELD = (
    "SELECT 1 FROM ds_mirror_locks WHERE key = $1 AND owner = $2 AND token = $3 AND expires_at > clock_timestamp() "
    "FOR UPDATE"  # a concurrent acquire of this key waits until the fenced write commits
)


class _PostgresBackend:
    def __init__(self, store: Any) -> None:
        self._store = store
        self._ready = False

    async def _pool(self) -> Any:
        pool = await self._store.open()
        if not self._ready:
            async with pool.acquire() as conn, conn.transaction():
                await conn.execute("SELECT pg_advisory_xact_lock($1)", _POSTGRES_DDL_LOCK)
                await conn.execute(_POSTGRES_DDL)
            self._ready = True
        return pool

    async def acquire(self, key: str, owner: str, lease_seconds: float) -> int | None:
        pool = await self._pool()
        return await pool.fetchval(
            "INSERT INTO ds_mirror_locks AS l (key, owner, token, expires_at) "
            "VALUES ($1, $2, 1, clock_timestamp() + make_interval(secs => $3::float8)) "
            "ON CONFLICT (key) DO UPDATE SET owner = EXCLUDED.owner, token = l.token + 1, "
            "expires_at = EXCLUDED.expires_at WHERE l.expires_at <= clock_timestamp() "
            "RETURNING token",
            key,
            owner,
            lease_seconds,
        )

    async def renew(self, key: str, owner: str, token: int, lease_seconds: float) -> bool:
        pool = await self._pool()
        status = await pool.execute(
            "UPDATE ds_mirror_locks SET expires_at = clock_timestamp() + make_interval(secs => $4::float8) "
            "WHERE key = $1 AND owner = $2 AND token = $3 AND expires_at > clock_timestamp()",
            key,
            owner,
            token,
            lease_seconds,
        )
        return status == "UPDATE 1"

    async def release(self, key: str, owner: str, token: int) -> None:
        pool = await self._pool()
        await pool.execute(
            "UPDATE ds_mirror_locks SET expires_at = '-infinity' WHERE key = $1 AND owner = $2 AND token = $3",
            key,
            owner,
            token,
        )

    async def get(self, key: str) -> MirrorRecord | None:
        pool = await self._pool()
        row = await pool.fetchrow("SELECT document_uid, action, version FROM ds_mirror_ledger WHERE key = $1", key)
        return None if row is None else MirrorRecord(row["document_uid"], _action(row["action"]), row["version"])

    async def put(self, key: str, owner: str, token: int, record: MirrorRecord) -> bool:
        pool = await self._pool()
        async with pool.acquire() as conn, conn.transaction():
            if await conn.fetchval(_POSTGRES_HELD, key, owner, token) is None:
                return False
            await conn.execute(
                "INSERT INTO ds_mirror_ledger (key, document_uid, action, version) VALUES ($1, $2, $3, $4) "
                "ON CONFLICT (key) DO UPDATE SET document_uid = EXCLUDED.document_uid, action = EXCLUDED.action, "
                "version = EXCLUDED.version",
                key,
                record.document_uid,
                record.action,
                record.version,
            )
            await conn.execute("DELETE FROM ds_mirror_intents WHERE key = $1 AND version <= $2", key, record.version)
            return True

    async def intend(self, key: str, owner: str, token: int, intent: MirrorIntent) -> bool:
        pool = await self._pool()
        async with pool.acquire() as conn, conn.transaction():
            if await conn.fetchval(_POSTGRES_HELD, key, owner, token) is None:
                return False
            await conn.execute(
                "INSERT INTO ds_mirror_intents (key, version, action, request) VALUES ($1, $2, $3, $4::jsonb) "
                "ON CONFLICT (key, version, action) DO UPDATE SET request = EXCLUDED.request",
                key,
                intent.version,
                intent.action,
                None if intent.request is None else json.dumps(intent.request),
            )
            return True

    async def pending_upsert(self, key: str, before_version: int) -> MirrorIntent | None:
        pool = await self._pool()
        row = await pool.fetchrow(
            "SELECT version, request FROM ds_mirror_intents WHERE key = $1 AND action = 'upsert' AND version < $2 "
            "ORDER BY version DESC LIMIT 1",
            key,
            before_version,
        )
        if row is None:
            return None
        return MirrorIntent("upsert", row["version"], json.loads(row["request"]) if row["request"] else None)

    async def abandon(self, key: str, owner: str, token: int, intent: MirrorIntent) -> bool:
        pool = await self._pool()
        async with pool.acquire() as conn, conn.transaction():
            if await conn.fetchval(_POSTGRES_HELD, key, owner, token) is None:
                return False
            await conn.execute(
                "DELETE FROM ds_mirror_intents WHERE key = $1 AND version = $2 AND action = $3",
                key,
                intent.version,
                intent.action,
            )
            return True

    async def bury(self, entry: OutboxEntry, error: MdragError) -> None:
        pool = await self._pool()
        await pool.execute(
            f"INSERT INTO ds_dead_letters ({_DEAD_LETTER_COLUMNS}) "
            "VALUES ($1,$2,$3,$4,$5,$6::jsonb,$7,$8,$9,$10,$11,1) "
            "ON CONFLICT (entry_id) DO UPDATE SET error_type = EXCLUDED.error_type, message = EXCLUDED.message, "
            "dead_count = ds_dead_letters.dead_count + 1",
            entry.id,
            entry.topic,
            entry.key,
            entry.aggregate_id,
            entry.version,
            json.dumps(entry.payload),
            entry.created_at,
            entry.attempts,
            entry.claimed_until,
            type(error).__name__,
            str(error),
        )

    async def buried(self) -> list[tuple[DeadLetter, int]]:
        pool = await self._pool()
        rows = await pool.fetch(f"SELECT {_DEAD_LETTER_COLUMNS} FROM ds_dead_letters ORDER BY created_at, entry_id")
        return [_dead_letter(r, r["payload"], r["created_at"], r["claimed_until"]) for r in rows]

    async def exhume(self, entry_id: str, dead_count: int) -> None:
        pool = await self._pool()
        await pool.execute("DELETE FROM ds_dead_letters WHERE entry_id = $1 AND dead_count = $2", entry_id, dead_count)
