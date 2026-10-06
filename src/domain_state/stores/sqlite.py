"""`Store` and `OutboxStore` on stdlib sqlite3 (WAL), run off the event loop with `asyncio.to_thread`.

One connection guarded by a lock. `commit` is a single `BEGIN IMMEDIATE` transaction: the op record insert
(its primary key is the D8 uniqueness check), CAS on the aggregate version, frame inserts and the commit's
outbox entries land together or roll back together
(R32, R36). `claim_outbox` stamps a lease in its own `BEGIN IMMEDIATE`, so two relays sharing the file never
claim the same entry within one lease. Compaction is detected, not stored: `read_frames` answers None when
the frames right after `since_version` are no longer present. `run_with_connection` lets an extension keep its own
tables in the same file (the mdrag extra's `ds_`-prefixed ledger tables).
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import TypeVar

from domain_state.errors import OpRecordTakenError, VersionConflictError
from domain_state.frames import FRAME_LIST, Frame
from domain_state.ports import Commit, DeadOutboxEntry, OpRecord, OutboxEntry, StoredAggregate

T = TypeVar("T")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS aggregates (
    id TEXT PRIMARY KEY, type TEXT NOT NULL, scope_id TEXT, version INTEGER NOT NULL, state TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS frames (
    aggregate_id TEXT NOT NULL, version INTEGER NOT NULL, seq INTEGER NOT NULL, item_id TEXT, json TEXT NOT NULL,
    PRIMARY KEY (aggregate_id, version, seq)
);
CREATE TABLE IF NOT EXISTS op_records (
    key TEXT NOT NULL, op_id TEXT NOT NULL, fingerprint TEXT NOT NULL, result TEXT NOT NULL,
    expires_at TEXT NOT NULL, PRIMARY KEY (key, op_id)
);
CREATE TABLE IF NOT EXISTS outbox (
    id TEXT PRIMARY KEY, topic TEXT NOT NULL, key TEXT NOT NULL, aggregate_id TEXT NOT NULL,
    version INTEGER NOT NULL, payload TEXT NOT NULL, created_at TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0, claimed_until TEXT, last_error TEXT
);
CREATE INDEX IF NOT EXISTS outbox_ready ON outbox (created_at, id);
CREATE TABLE IF NOT EXISTS outbox_dead (
    id TEXT PRIMARY KEY, topic TEXT NOT NULL, key TEXT NOT NULL, aggregate_id TEXT NOT NULL,
    version INTEGER NOT NULL, payload TEXT NOT NULL, created_at TEXT NOT NULL,
    attempts INTEGER NOT NULL, last_error TEXT, dead_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS outbox_dead_by_time ON outbox_dead (dead_at, id);
"""

_OUTBOX_LAST_ERROR_MIGRATION = "ALTER TABLE outbox ADD COLUMN last_error TEXT"
"""For an `outbox` table created before dead letters existed; `CREATE TABLE IF NOT EXISTS` leaves it as it was."""


def _ts(value: datetime) -> str:
    """Fixed-width UTC text, so SQL string comparison and ORDER BY agree with time order."""
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f+00:00")


class SqliteStore:
    def __init__(self, path: str = ":memory:") -> None:
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=30)
        if path != ":memory:":
            self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(_SCHEMA)
        if not self._has_last_error():
            self._migrate_last_error()
        self._before_commit: list[Callable[[], Awaitable[object]]] = []
        self._in_hook = False

    def _has_last_error(self) -> bool:
        return "last_error" in {row[1] for row in self._conn.execute("PRAGMA table_info(outbox)")}

    def _migrate_last_error(self) -> None:
        """Re-checked under the write lock: another process opening the same old file may have added the column
        since the check, and a second `ADD COLUMN` would fail with "duplicate column name"."""
        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            if not self._has_last_error():
                conn.execute(_OUTBOX_LAST_ERROR_MIGRATION)
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # --- Store port -------------------------------------------------------------------------------

    async def load(self, aggregate_id: str) -> StoredAggregate | None:
        return await self._run(self._load, aggregate_id)

    async def commit(self, commit: Commit) -> None:
        if self._before_commit and not self._in_hook:
            self._in_hook = True
            try:
                await self._before_commit.pop(0)()
            finally:
                self._in_hook = False
        await self._run(self._commit, commit)

    async def get_op_record(self, key: str, op_id: str, now: datetime) -> OpRecord | None:
        return await self._run(self._get_op_record, key, op_id, now)

    async def read_frames(self, aggregate_id: str, since_version: int) -> list[Frame] | None:
        return await self._run(self._read_frames, aggregate_id, since_version)

    async def history(self, aggregate_id: str, item_id: str | None = None) -> list[Frame]:
        return await self._run(self._history, aggregate_id, item_id)

    # --- OutboxStore port -------------------------------------------------------------------------

    async def claim_outbox(
        self,
        now: datetime,
        *,
        limit: int = 100,
        lease: timedelta = timedelta(minutes=5),
        max_attempts: int | None = None,
    ) -> list[OutboxEntry]:
        return await self._run(self._claim_outbox, now, limit, lease, max_attempts)

    async def mark_outbox_done(self, entry_ids: list[str]) -> None:
        await self._run(self._mark_outbox_done, list(entry_ids))

    async def record_outbox_failures(self, errors: dict[str, str]) -> None:
        await self._run(self._record_outbox_failures, dict(errors))

    async def park_exhausted_outbox(self, now: datetime, max_attempts: int) -> list[str]:
        return await self._run(self._park_exhausted_outbox, now, max_attempts)

    async def dead_outbox(self, *, limit: int = 100) -> list[DeadOutboxEntry]:
        return await self._run(self._dead_outbox, limit)

    async def replay_dead_outbox(self, entry_ids: list[str]) -> list[str]:
        return await self._run(self._replay_dead_outbox, list(entry_ids))

    # --- extensions ------------------------------------------------------------------------------

    async def run_with_connection(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        """Run `fn(connection)` on the store's connection, under its lock and off the event loop. For an extension
        that keeps its own tables in this file. The connection is in autocommit mode: `fn` opens and ends any
        transaction it needs, and must not leave one open."""
        return await self._run(fn, self._conn)

    # --- test hooks --------------------------------------------------------------------------------

    def compact(self, aggregate_id: str, through_version: int) -> None:
        """Drop frames with version <= through_version, as a retention job would."""
        with self._lock:
            self._conn.execute(
                "DELETE FROM frames WHERE aggregate_id = ? AND version <= ?", (aggregate_id, through_version)
            )

    def run_before_next_commit(self, action: Callable[[], Awaitable[object]]) -> None:
        """Simulate another writer winning the race: `action` runs after the next commit's caller has loaded
        and applied, but before its transaction starts, so that commit's CAS loses (as `InMemoryStore`)."""
        self._before_commit.append(action)

    # --- internals (run in a worker thread) -------------------------------------------------------

    async def _run(self, fn, *args):
        def locked():
            with self._lock:
                return fn(*args)

        return await asyncio.to_thread(locked)

    def _load(self, aggregate_id: str) -> StoredAggregate | None:
        row = self._conn.execute(
            "SELECT type, scope_id, version, state FROM aggregates WHERE id = ?", (aggregate_id,)
        ).fetchone()
        if row is None:
            return None
        return StoredAggregate(type=row[0], id=aggregate_id, scope_id=row[1], version=row[2], state=json.loads(row[3]))

    def _commit(self, c: Commit) -> None:
        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            if c.op_record is not None:
                # D8: (key, op_id) is the primary key, so the INSERT itself is the uniqueness check. A record that
                # had expired by the time this one was made is cleared first; a live one makes the INSERT fail.
                r = c.op_record
                if r.created_at is not None:
                    conn.execute(
                        "DELETE FROM op_records WHERE key = ? AND op_id = ? AND expires_at <= ?",
                        (r.key, r.op_id, _ts(r.created_at)),
                    )
                try:
                    conn.execute(
                        "INSERT INTO op_records (key, op_id, fingerprint, result, expires_at) VALUES (?, ?, ?, ?, ?)",
                        (r.key, r.op_id, r.fingerprint, json.dumps(r.result), _ts(r.expires_at)),
                    )
                except sqlite3.IntegrityError:
                    raise OpRecordTakenError(f"op_id {r.op_id} is already recorded under {r.key}") from None
            row = conn.execute("SELECT version FROM aggregates WHERE id = ?", (c.aggregate_id,)).fetchone()
            current = row[0] if row is not None else None
            if current != c.expected_version:
                raise VersionConflictError(
                    f"aggregate {c.aggregate_id} is at version {current}, expected {c.expected_version}",
                    current_version=current,
                )
            conn.execute(
                "INSERT INTO aggregates (id, type, scope_id, version, state) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET type=excluded.type, scope_id=excluded.scope_id, "
                "version=excluded.version, state=excluded.state",
                (c.aggregate_id, c.aggregate_type, c.scope_id, c.new_version, json.dumps(c.state)),
            )
            for frame in c.frames:
                conn.execute(
                    "INSERT INTO frames (aggregate_id, version, seq, item_id, json) VALUES (?, ?, ?, ?, ?)",
                    (
                        c.aggregate_id,
                        frame.version,
                        frame.seq,
                        getattr(frame, "item_id", None),
                        frame.model_dump_json(),
                    ),
                )
            for e in c.outbox:
                conn.execute(
                    "INSERT INTO outbox (id, topic, key, aggregate_id, version, payload, created_at, attempts, "
                    "claimed_until) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        e.id,
                        e.topic,
                        e.key,
                        e.aggregate_id,
                        e.version,
                        json.dumps(e.payload),
                        _ts(e.created_at),
                        e.attempts,
                        _ts(e.claimed_until) if e.claimed_until is not None else None,
                    ),
                )
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")

    def _claim_outbox(self, now: datetime, limit: int, lease: timedelta, max_attempts: int | None) -> list[OutboxEntry]:
        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            rows = conn.execute(
                "SELECT id, topic, key, aggregate_id, version, payload, created_at, attempts, last_error FROM outbox "
                "WHERE (claimed_until IS NULL OR claimed_until <= ?) AND (? IS NULL OR attempts < ?) "
                "ORDER BY created_at, id LIMIT ?",
                (_ts(now), max_attempts, max_attempts, limit),
            ).fetchall()
            until = now + lease
            conn.executemany(
                "UPDATE outbox SET claimed_until = ?, attempts = attempts + 1 WHERE id = ?",
                [(_ts(until), row[0]) for row in rows],
            )
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")
        return [
            OutboxEntry(
                id=row[0],
                topic=row[1],
                key=row[2],
                aggregate_id=row[3],
                version=row[4],
                payload=json.loads(row[5]),
                created_at=datetime.fromisoformat(row[6]),
                attempts=row[7] + 1,
                claimed_until=until,
                last_error=row[8],
            )
            for row in rows
        ]

    def _mark_outbox_done(self, entry_ids: list[str]) -> None:
        self._conn.executemany("DELETE FROM outbox WHERE id = ?", [(i,) for i in entry_ids])

    def _record_outbox_failures(self, errors: dict[str, str]) -> None:
        self._conn.executemany(
            "UPDATE outbox SET last_error = ? WHERE id = ?", [(error, entry_id) for entry_id, error in errors.items()]
        )

    def _in_transaction(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            result = fn(conn)
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")
        return result

    def _park_exhausted_outbox(self, now: datetime, max_attempts: int) -> list[str]:
        def park(conn: sqlite3.Connection) -> list[str]:
            ids = [
                row[0]
                for row in conn.execute(
                    "SELECT id FROM outbox WHERE attempts >= ? AND (claimed_until IS NULL OR claimed_until <= ?) "
                    "ORDER BY created_at, id",
                    (max_attempts, _ts(now)),
                )
            ]
            for entry_id in ids:
                conn.execute(
                    "INSERT INTO outbox_dead (id, topic, key, aggregate_id, version, payload, created_at, attempts, "
                    "last_error, dead_at) SELECT id, topic, key, aggregate_id, version, payload, created_at, "
                    "attempts, last_error, ? FROM outbox WHERE id = ?",
                    (_ts(now), entry_id),
                )
                conn.execute("DELETE FROM outbox WHERE id = ?", (entry_id,))
            return ids

        return self._in_transaction(park)

    def _dead_outbox(self, limit: int) -> list[DeadOutboxEntry]:
        rows = self._conn.execute(
            "SELECT id, topic, key, aggregate_id, version, payload, created_at, attempts, last_error, dead_at "
            "FROM outbox_dead ORDER BY dead_at, id LIMIT ?",
            (limit,),
        ).fetchall()
        return [
            DeadOutboxEntry(
                id=row[0],
                topic=row[1],
                key=row[2],
                aggregate_id=row[3],
                version=row[4],
                payload=json.loads(row[5]),
                created_at=datetime.fromisoformat(row[6]),
                attempts=row[7],
                last_error=row[8],
                dead_at=datetime.fromisoformat(row[9]),
            )
            for row in rows
        ]

    def _replay_dead_outbox(self, entry_ids: list[str]) -> list[str]:
        def replay(conn: sqlite3.Connection) -> list[str]:
            replayed = []
            for entry_id in entry_ids:
                cursor = conn.execute(
                    "INSERT INTO outbox (id, topic, key, aggregate_id, version, payload, created_at, attempts, "
                    "claimed_until, last_error) SELECT id, topic, key, aggregate_id, version, payload, created_at, "
                    "0, NULL, NULL FROM outbox_dead WHERE id = ?",
                    (entry_id,),
                )
                if cursor.rowcount:
                    conn.execute("DELETE FROM outbox_dead WHERE id = ?", (entry_id,))
                    replayed.append(entry_id)
            return replayed

        return self._in_transaction(replay)

    def _get_op_record(self, key: str, op_id: str, now: datetime) -> OpRecord | None:
        row = self._conn.execute(
            "SELECT fingerprint, result, expires_at FROM op_records WHERE key = ? AND op_id = ?", (key, op_id)
        ).fetchone()
        if row is None:
            return None
        expires_at = datetime.fromisoformat(row[2])
        if expires_at <= now:
            return None
        return OpRecord(key=key, op_id=op_id, fingerprint=row[0], result=json.loads(row[1]), expires_at=expires_at)

    def _frames(self, sql: str, params: tuple) -> list[Frame]:
        rows = self._conn.execute(sql, params).fetchall()
        return FRAME_LIST.validate_json("[" + ",".join(r[0] for r in rows) + "]")

    def _read_frames(self, aggregate_id: str, since_version: int) -> list[Frame] | None:
        frames = self._frames(
            "SELECT json FROM frames WHERE aggregate_id = ? AND version > ? ORDER BY version, seq",
            (aggregate_id, since_version),
        )
        head = self._conn.execute("SELECT version FROM aggregates WHERE id = ?", (aggregate_id,)).fetchone()
        head_version = head[0] if head is not None else since_version
        first = frames[0].version if frames else None
        if (first is None and head_version > since_version) or (first is not None and first > since_version + 1):
            return None
        return frames

    def _history(self, aggregate_id: str, item_id: str | None) -> list[Frame]:
        if item_id is None:
            return self._frames("SELECT json FROM frames WHERE aggregate_id = ? ORDER BY version, seq", (aggregate_id,))
        return self._frames(
            "SELECT json FROM frames WHERE aggregate_id = ? AND item_id = ? ORDER BY version, seq",
            (aggregate_id, item_id),
        )
