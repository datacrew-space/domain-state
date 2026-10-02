"""Store-backed `MirrorLedger` and dead-letter sink: the mirror's state in the same database as the outbox.

`StoreMirrorLedger(store)` and `StoreDeadLetters(store)` take a `SqliteStore` or a `PostgresStore` and use the
`mirror_ledger` and `dead_letters` tables that store created beside its outbox (same file or schema). A host
that restarts builds new ones over the same database and loses nothing: the ledger still knows each live
mirror's `document_uid`, the dead letters are still there to replay.

Mutual exclusion (`MirrorLedger.exclusive`):

- Postgres holds a transaction on one pooled connection for the whole block. It inserts the key's row if
  missing and locks it with `SELECT ... FOR UPDATE`, so a second worker, in this process or another, waits on
  that row. `get` and `put` run in the same transaction and commit when the block exits; a block that raises
  rolls back. It occupies one pool connection per key in flight.
- SQLite cannot hold a row lock without blocking every other writer, so it takes a lease row in `mirror_locks`
  (an in-process lock first, so workers of one process queue without polling). A worker that dies holding the
  lease frees it when `lease_seconds` passes; set it longer than the slowest mdrag call.

`put` is durable when it returns, but it is not in the transaction that acknowledges the outbox entry: the
relay acknowledges after the handler returns, and the handler is the only writer of this ledger. A crash
between the two replays the entry, and the ledger (same version, same action) drops it without calling mdrag.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import UTC, datetime
from typing import Any, Protocol

from domain_state.mdrag.errors import MdragError, UnsupportedLedgerStoreError
from domain_state.mdrag.mirror import Action, DeadLetter, MirrorRecord
from domain_state.ports import OutboxEntry


class _Backend(Protocol):
    def exclusive(self, key: str) -> AbstractAsyncContextManager[None]: ...
    async def get(self, key: str) -> MirrorRecord | None: ...
    async def put(self, key: str, record: MirrorRecord) -> None: ...
    async def bury(self, entry: OutboxEntry, error: MdragError) -> None: ...
    async def buried(self) -> list[tuple[DeadLetter, int]]: ...
    async def exhume(self, entry_id: str, dead_count: int) -> None: ...


def _backend_for(store: Any, lease_seconds: float) -> _Backend:
    from domain_state.stores.sqlite import SqliteStore

    if isinstance(store, SqliteStore):
        return _SqliteBackend(store, lease_seconds)
    if callable(getattr(store, "open", None)) and hasattr(store, "claim_outbox"):  # PostgresStore, without asyncpg
        return _PostgresBackend(store)
    raise UnsupportedLedgerStoreError(
        f"{type(store).__name__} has no durable mirror tables; use SqliteStore or PostgresStore"
    )


class StoreMirrorLedger:
    """A `MirrorLedger` over a `SqliteStore` or `PostgresStore`. See the module docstring for the locking."""

    def __init__(self, store: Any, *, lease_seconds: float = 300.0) -> None:
        self._backend = _backend_for(store, lease_seconds)

    def exclusive(self, key: str) -> AbstractAsyncContextManager[None]:
        return self._backend.exclusive(key)

    async def get(self, key: str) -> MirrorRecord | None:
        return await self._backend.get(key)

    async def put(self, key: str, record: MirrorRecord) -> None:
        await self._backend.put(key, record)


class StoreDeadLetters:
    """A durable `DeadLetterSink`: calling it records the entry whole. `letters()` lists them, `replay(handler)`
    hands them back to a handler and removes each one that was delivered (or was dead-lettered afresh, which
    keeps its new row)."""

    def __init__(self, store: Any) -> None:
        self._backend = _backend_for(store, 0)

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


# --- SQLite -------------------------------------------------------------------------------------------------


class _SqliteBackend:
    def __init__(self, store: Any, lease_seconds: float) -> None:
        self._store = store
        self._lease = lease_seconds
        self._local: dict[str, tuple[asyncio.Lock, int]] = {}

    @asynccontextmanager
    async def exclusive(self, key: str) -> AsyncIterator[None]:
        lock, users = self._local.get(key) or (asyncio.Lock(), 0)
        self._local[key] = (lock, users + 1)
        try:
            async with lock:
                owner = uuid.uuid4().hex
                while not await self._store._run(self._try_lease, key, owner):
                    await asyncio.sleep(0.02)
                try:
                    yield
                finally:
                    await self._store._run(self._release, key, owner)
        finally:
            lock, users = self._local[key]
            if users == 1:
                del self._local[key]
            else:
                self._local[key] = (lock, users - 1)

    def _try_lease(self, key: str, owner: str) -> bool:
        conn, now = self._store._conn, time.time()
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute("DELETE FROM mirror_locks WHERE key = ? AND expires_at <= ?", (key, now))
            taken = (
                conn.execute(
                    "INSERT OR IGNORE INTO mirror_locks (key, owner, expires_at) VALUES (?, ?, ?)",
                    (key, owner, now + self._lease),
                ).rowcount
                == 1
            )
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")
        return taken

    def _release(self, key: str, owner: str) -> None:
        self._store._conn.execute("DELETE FROM mirror_locks WHERE key = ? AND owner = ?", (key, owner))

    async def get(self, key: str) -> MirrorRecord | None:
        row = await self._store._run(
            lambda: self._store._conn.execute(
                "SELECT document_uid, action, version FROM mirror_ledger WHERE key = ?", (key,)
            ).fetchone()
        )
        return None if row is None else MirrorRecord(row[0], row[1], row[2])

    async def put(self, key: str, record: MirrorRecord) -> None:
        await self._store._run(
            lambda: self._store._conn.execute(
                "INSERT INTO mirror_ledger (key, document_uid, action, version) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET document_uid=excluded.document_uid, action=excluded.action, "
                "version=excluded.version",
                (key, record.document_uid, record.action, record.version),
            )
        )

    async def bury(self, entry: OutboxEntry, error: MdragError) -> None:
        def run() -> None:
            self._store._conn.execute(
                "INSERT INTO dead_letters (entry_id, topic, key, aggregate_id, version, payload, created_at, "
                "attempts, claimed_until, error_type, message, dead_count) VALUES (?,?,?,?,?,?,?,?,?,?,?,1) "
                "ON CONFLICT(entry_id) DO UPDATE SET error_type=excluded.error_type, message=excluded.message, "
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

        await self._store._run(run)

    async def buried(self) -> list[tuple[DeadLetter, int]]:
        rows = await self._store._run(
            lambda: self._store._conn.execute(
                "SELECT entry_id, topic, key, aggregate_id, version, payload, created_at, attempts, claimed_until, "
                "error_type, message, dead_count FROM dead_letters ORDER BY created_at, entry_id"
            ).fetchall()
        )
        return [
            (
                DeadLetter(
                    OutboxEntry(
                        id=r[0],
                        topic=r[1],
                        key=r[2],
                        aggregate_id=r[3],
                        version=r[4],
                        payload=json.loads(r[5]),
                        created_at=datetime.fromisoformat(r[6]),
                        attempts=r[7],
                        claimed_until=datetime.fromisoformat(r[8]) if r[8] else None,
                    ),
                    r[9],
                    r[10],
                ),
                r[11],
            )
            for r in rows
        ]

    async def exhume(self, entry_id: str, dead_count: int) -> None:
        await self._store._run(
            lambda: self._store._conn.execute(
                "DELETE FROM dead_letters WHERE entry_id = ? AND dead_count = ?", (entry_id, dead_count)
            )
        )


# --- Postgres -----------------------------------------------------------------------------------------------


class _PostgresBackend:
    def __init__(self, store: Any) -> None:
        self._store = store
        self._held: dict[str, Any] = {}  # key -> the connection whose transaction holds that key's row lock

    @asynccontextmanager
    async def exclusive(self, key: str) -> AsyncIterator[None]:
        pool = await self._store.open()
        async with pool.acquire() as conn:
            tx = conn.transaction()
            await tx.start()
            try:
                # The placeholder (NULL action) only makes the row exist to lock; it never outlives the block.
                await conn.execute("INSERT INTO mirror_ledger (key) VALUES ($1) ON CONFLICT (key) DO NOTHING", key)
                await conn.fetchrow("SELECT key FROM mirror_ledger WHERE key = $1 FOR UPDATE", key)
                self._held[key] = conn
                try:
                    yield
                finally:
                    del self._held[key]
                await conn.execute("DELETE FROM mirror_ledger WHERE key = $1 AND action IS NULL", key)
            except BaseException:
                await tx.rollback()
                raise
            else:
                await tx.commit()

    async def _conn_or_pool(self, key: str) -> Any:
        return self._held.get(key) or await self._store.open()

    async def get(self, key: str) -> MirrorRecord | None:
        row = await (await self._conn_or_pool(key)).fetchrow(
            "SELECT document_uid, action, version FROM mirror_ledger WHERE key = $1 AND action IS NOT NULL", key
        )
        return None if row is None else MirrorRecord(row["document_uid"], _action(row["action"]), row["version"])

    async def put(self, key: str, record: MirrorRecord) -> None:
        await (await self._conn_or_pool(key)).execute(
            "INSERT INTO mirror_ledger (key, document_uid, action, version) VALUES ($1, $2, $3, $4) "
            "ON CONFLICT (key) DO UPDATE SET document_uid = EXCLUDED.document_uid, action = EXCLUDED.action, "
            "version = EXCLUDED.version",
            key,
            record.document_uid,
            record.action,
            record.version,
        )

    async def bury(self, entry: OutboxEntry, error: MdragError) -> None:
        pool = await self._store.open()
        await pool.execute(
            "INSERT INTO dead_letters (entry_id, topic, key, aggregate_id, version, payload, created_at, attempts, "
            "claimed_until, error_type, message, dead_count) VALUES ($1,$2,$3,$4,$5,$6::jsonb,$7,$8,$9,$10,$11,1) "
            "ON CONFLICT (entry_id) DO UPDATE SET error_type = EXCLUDED.error_type, message = EXCLUDED.message, "
            "dead_count = dead_letters.dead_count + 1",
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
        pool = await self._store.open()
        rows = await pool.fetch("SELECT * FROM dead_letters ORDER BY created_at, entry_id")
        return [
            (
                DeadLetter(
                    OutboxEntry(
                        id=r["entry_id"],
                        topic=r["topic"],
                        key=r["key"],
                        aggregate_id=r["aggregate_id"],
                        version=r["version"],
                        payload=json.loads(r["payload"]),
                        created_at=r["created_at"],
                        attempts=r["attempts"],
                        claimed_until=r["claimed_until"],
                    ),
                    r["error_type"],
                    r["message"],
                ),
                r["dead_count"],
            )
            for r in rows
        ]

    async def exhume(self, entry_id: str, dead_count: int) -> None:
        pool = await self._store.open()
        await pool.execute("DELETE FROM dead_letters WHERE entry_id = $1 AND dead_count = $2", entry_id, dead_count)


def _action(value: str) -> Action:
    return "withdraw" if value == "withdraw" else "upsert"
