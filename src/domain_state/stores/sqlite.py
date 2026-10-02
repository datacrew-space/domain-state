"""`Store` and `OutboxStore` on stdlib sqlite3 (WAL), run off the event loop with `asyncio.to_thread`.

One connection guarded by a lock. `commit` is a single `BEGIN IMMEDIATE` transaction: the op record insert
(its primary key is the D8 uniqueness check), CAS on the aggregate version, frame inserts and the commit's
outbox entries land together or roll back together
(R32, R36). `claim_outbox` stamps a lease in its own `BEGIN IMMEDIATE`, so two relays sharing the file never
claim the same entry within one lease. The `mirror_ledger`, `mirror_locks` and `dead_letters`
tables sit beside the outbox for the mdrag extra's `StoreMirrorLedger` and `StoreDeadLetters`. Compaction is detected, not stored: `read_frames` answers None when
the frames right after `since_version` are no longer present.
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
from domain_state.ports import Commit, OpRecord, OutboxEntry, StoredAggregate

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
    attempts INTEGER NOT NULL DEFAULT 0, claimed_until TEXT
);
CREATE INDEX IF NOT EXISTS outbox_ready ON outbox (created_at, id);
CREATE TABLE IF NOT EXISTS mirror_ledger (
    key TEXT PRIMARY KEY, document_uid TEXT, action TEXT NOT NULL, version INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS mirror_locks (key TEXT PRIMARY KEY, owner TEXT NOT NULL, expires_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS dead_letters (
    entry_id TEXT PRIMARY KEY, topic TEXT NOT NULL, key TEXT NOT NULL, aggregate_id TEXT NOT NULL,
    version INTEGER NOT NULL, payload TEXT NOT NULL, created_at TEXT NOT NULL, attempts INTEGER NOT NULL,
    claimed_until TEXT, error_type TEXT NOT NULL, message TEXT NOT NULL, dead_count INTEGER NOT NULL
);
"""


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
        self._before_commit: list[Callable[[], Awaitable[object]]] = []
        self._in_hook = False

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
        self, now: datetime, *, limit: int = 100, lease: timedelta = timedelta(minutes=5)
    ) -> list[OutboxEntry]:
        return await self._run(self._claim_outbox, now, limit, lease)

    async def mark_outbox_done(self, entry_ids: list[str]) -> None:
        await self._run(self._mark_outbox_done, list(entry_ids))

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

    def _claim_outbox(self, now: datetime, limit: int, lease: timedelta) -> list[OutboxEntry]:
        conn = self._conn
        conn.execute("BEGIN IMMEDIATE")
        try:
            rows = conn.execute(
                "SELECT id, topic, key, aggregate_id, version, payload, created_at, attempts FROM outbox "
                "WHERE claimed_until IS NULL OR claimed_until <= ? ORDER BY created_at, id LIMIT ?",
                (_ts(now), limit),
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
            )
            for row in rows
        ]

    def _mark_outbox_done(self, entry_ids: list[str]) -> None:
        self._conn.executemany("DELETE FROM outbox WHERE id = ?", [(i,) for i in entry_ids])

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
