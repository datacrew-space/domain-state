"""`Store` and `OutboxStore` on Postgres via asyncpg (the `postgres` extra).

`commit` is one transaction: the op record upsert (the `(key, op_id)` primary key is the D8 uniqueness check,
done first), the CAS on the aggregate version (`UPDATE ... WHERE version = $n`, or `INSERT ... ON CONFLICT DO
NOTHING` for a create), frame inserts and the commit's outbox entries land together or roll back together
(R32, R36). `claim_outbox` stamps the lease with one `UPDATE` over rows picked `FOR UPDATE SKIP LOCKED`, so
concurrent relays never claim the same entry within one lease. Compaction is detected, not stored, as in
`SqliteStore`. The pool is opened lazily on first use, so the constructor is synchronous. An extension that keeps
its own tables beside these (an optional extra's `ds_`-prefixed ledger tables) uses the pool `open()` returns, whose
connections already have the store's `schema` on their search_path.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime, timedelta
from typing import Any

import asyncpg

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

_SCHEMA_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")

_DDL = """
CREATE TABLE IF NOT EXISTS aggregates (
    id TEXT PRIMARY KEY, type TEXT NOT NULL, scope_id TEXT, version BIGINT NOT NULL, state JSONB NOT NULL
);
CREATE TABLE IF NOT EXISTS frames (
    aggregate_id TEXT NOT NULL, version BIGINT NOT NULL, seq INTEGER NOT NULL, item_id TEXT, body JSONB NOT NULL,
    PRIMARY KEY (aggregate_id, version, seq)
);
CREATE INDEX IF NOT EXISTS frames_by_item ON frames (aggregate_id, item_id);
CREATE TABLE IF NOT EXISTS op_records (
    key TEXT NOT NULL, op_id TEXT NOT NULL, fingerprint TEXT NOT NULL, result JSONB NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL, created_at TIMESTAMPTZ, PRIMARY KEY (key, op_id)
);
CREATE INDEX IF NOT EXISTS op_records_expiry ON op_records (expires_at);
CREATE TABLE IF NOT EXISTS outbox (
    id TEXT COLLATE "C" PRIMARY KEY, topic TEXT NOT NULL, key TEXT NOT NULL, aggregate_id TEXT NOT NULL,
    version BIGINT NOT NULL, payload JSONB NOT NULL, created_at TIMESTAMPTZ NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0, claimed_until TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS outbox_ready ON outbox (created_at, id);
"""
_LISTING_INDEX = "CREATE INDEX IF NOT EXISTS aggregates_by_owner ON aggregates (owner_id, updated_at DESC, id DESC)"
# Listing columns for a database made by an earlier version. They are added only when missing (`ADD COLUMN IF NOT
# EXISTS` would take an exclusive table lock on every start), nullable so the change is instant. The index is
# created only when `pg_indexes` does not list it: `CREATE INDEX IF NOT EXISTS` takes a lock on the table before it
# notices the index exists, so running it on every start would block writes for no reason. The first start after
# an upgrade does build it (not concurrently, under the schema advisory lock), which blocks writes to `aggregates`
# for the time that takes; on a large table create it beforehand with `CREATE INDEX CONCURRENTLY`.
_LISTING_COLUMNS = (
    ("owner_id", "TEXT"),
    ("created_at", "TIMESTAMPTZ"),
    ("updated_at", "TIMESTAMPTZ"),
    ("listing_checked", "BOOLEAN"),  # true once a backfill found no owner to give: it is not looked at again
)
_LISTING_INDEX_NAME = "aggregates_by_owner"

_SCHEMA_LOCK = 0x646F6D7374  # pg_advisory_xact_lock key serialising concurrent ensure_schema calls


def _check_schema(schema: str) -> str:
    if not _SCHEMA_NAME.match(schema):
        raise ValueError(f"invalid Postgres schema name {schema!r}: use letters, digits and underscores")
    return schema


async def ensure_schema(conn: asyncpg.Connection, schema: str | None = None) -> None:
    """Create the store's tables (and `schema`, if given) when missing. Idempotent and safe to race: the DDL
    runs under a transaction-scoped advisory lock. With `schema`, tables are created there, not on the
    connection's search_path."""
    async with conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock($1)", _SCHEMA_LOCK)
        if schema is not None:
            await conn.execute(f'CREATE SCHEMA IF NOT EXISTS "{_check_schema(schema)}"')
            await conn.execute(f'SET LOCAL search_path TO "{schema}"')
        await conn.execute(_DDL)
        have = {
            row["column_name"]
            for row in await conn.fetch(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = current_schema() AND table_name = 'aggregates'"
            )
        }
        for name, kind in _LISTING_COLUMNS:
            if name not in have:
                await conn.execute(f"ALTER TABLE aggregates ADD COLUMN {name} {kind}")
        indexed = await conn.fetchval(
            "SELECT true FROM pg_indexes WHERE schemaname = current_schema() AND tablename = 'aggregates' "
            "AND indexname = $1",
            _LISTING_INDEX_NAME,
        )
        if not indexed:
            await conn.execute(_LISTING_INDEX)


class PostgresStore:
    """`dsn` is any asyncpg/libpq connection string. `schema` confines every table to that Postgres schema
    (created if missing), so several stores or test runs can share one database. `pool_kwargs` go to
    `asyncpg.create_pool`."""

    def __init__(self, dsn: str, *, schema: str | None = None, **pool_kwargs: Any) -> None:
        self._dsn = dsn
        self._schema = _check_schema(schema) if schema is not None else None
        self._pool_kwargs = pool_kwargs
        self._pool: asyncpg.Pool | None = None
        self._opening = asyncio.Lock()
        self._before_commit: list[Callable[[], Awaitable[object]]] = []
        self._in_hook = False

    async def open(self) -> asyncpg.Pool:
        """Open the pool and ensure the schema. Called by every operation; call it early to fail fast."""
        if self._pool is not None:
            return self._pool
        async with self._opening:
            if self._pool is None:
                kwargs = dict(self._pool_kwargs)
                if self._schema is not None:
                    settings = dict(kwargs.pop("server_settings", None) or {})
                    settings["search_path"] = f'"{self._schema}"'
                    kwargs["server_settings"] = settings
                pool = await asyncpg.create_pool(self._dsn, **kwargs)
                async with pool.acquire() as conn:
                    await ensure_schema(conn, self._schema)
                self._pool = pool
        return self._pool

    async def close(self) -> None:
        if self._pool is not None:
            pool, self._pool = self._pool, None
            await pool.close()

    # --- Store port -------------------------------------------------------------------------------

    async def load(self, aggregate_id: str) -> StoredAggregate | None:
        pool = await self.open()
        row = await pool.fetchrow("SELECT type, scope_id, version, state FROM aggregates WHERE id = $1", aggregate_id)
        if row is None:
            return None
        return StoredAggregate(
            type=row["type"],
            id=aggregate_id,
            scope_id=row["scope_id"],
            version=row["version"],
            state=json.loads(row["state"]),
        )

    async def commit(self, commit: Commit) -> None:
        if self._before_commit and not self._in_hook:
            self._in_hook = True
            try:
                await self._before_commit.pop(0)()
            finally:
                self._in_hook = False
        pool = await self.open()
        async with pool.acquire() as conn, conn.transaction():
            await self._commit(conn, commit)

    async def get_op_record(self, key: str, op_id: str, now: datetime) -> OpRecord | None:
        pool = await self.open()
        row = await pool.fetchrow(
            "SELECT fingerprint, result, expires_at, created_at FROM op_records WHERE key = $1 AND op_id = $2",
            key,
            op_id,
        )
        if row is None or row["expires_at"] <= now:
            return None
        return OpRecord(
            key=key,
            op_id=op_id,
            fingerprint=row["fingerprint"],
            result=json.loads(row["result"]),
            expires_at=row["expires_at"],
            created_at=row["created_at"],
        )

    async def read_frames(self, aggregate_id: str, since_version: int) -> list[Frame] | None:
        pool = await self.open()
        async with pool.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
            frames = await self._frames(
                conn,
                "SELECT body FROM frames WHERE aggregate_id = $1 AND version > $2 ORDER BY version, seq",
                aggregate_id,
                since_version,
            )
            head = await conn.fetchval("SELECT version FROM aggregates WHERE id = $1", aggregate_id)
        head_version = head if head is not None else since_version
        first = frames[0].version if frames else None
        if (first is None and head_version > since_version) or (first is not None and first > since_version + 1):
            return None
        return frames

    async def history(self, aggregate_id: str, item_id: str | None = None) -> list[Frame]:
        pool = await self.open()
        async with pool.acquire() as conn:
            if item_id is None:
                return await self._frames(
                    conn, "SELECT body FROM frames WHERE aggregate_id = $1 ORDER BY version, seq", aggregate_id
                )
            return await self._frames(
                conn,
                "SELECT body FROM frames WHERE aggregate_id = $1 AND item_id = $2 ORDER BY version, seq",
                aggregate_id,
                item_id,
            )

    # --- ListingStore port ------------------------------------------------------------------------

    async def list_owned(
        self, owner_id: str, types: Sequence[str], *, limit: int, after: ListPosition | None = None
    ) -> list[ListedAggregate]:
        pool = await self.open()
        rows = await pool.fetch(
            """
            SELECT id, type, scope_id, version, state, created_at, updated_at FROM aggregates
            WHERE owner_id = $1 AND type = ANY($2::text[]) AND created_at IS NOT NULL AND updated_at IS NOT NULL
              AND ($3::timestamptz IS NULL OR (updated_at, id) < ($3, $4))
            ORDER BY updated_at DESC, id DESC LIMIT $5
            """,
            owner_id,
            list(types),
            after.updated_at if after is not None else None,
            after.id if after is not None else None,
            limit,
        )
        return [
            ListedAggregate(
                id=row["id"],
                type=row["type"],
                scope_id=row["scope_id"],
                version=row["version"],
                state=json.loads(row["state"]),
                created_at=row["created_at"],
                updated_at=row["updated_at"],
            )
            for row in rows
        ]

    async def backfill_listing(self) -> ListingBackfill:
        return await run_backfill(self)

    async def unplaced_ids(self, after_id: str, limit: int) -> list[str]:
        pool = await self.open()
        rows = await pool.fetch(
            "SELECT id FROM aggregates WHERE owner_id IS NULL AND listing_checked IS NULL AND id > $1 "
            "ORDER BY id LIMIT $2",
            after_id,
            limit,
        )
        return [row["id"] for row in rows]

    async def edge_frames(self, aggregate_id: str) -> tuple[Frame | None, Frame | None]:
        pool = await self.open()
        async with pool.acquire() as conn:
            return await self._edge_frame(conn, aggregate_id, "ASC"), await self._edge_frame(conn, aggregate_id, "DESC")

    async def place(self, aggregate_id: str, fields: tuple[str, datetime, datetime] | None) -> bool:
        pool = await self.open()
        if fields is None:
            status = await pool.execute(
                "UPDATE aggregates SET listing_checked = true "
                "WHERE id = $1 AND owner_id IS NULL AND listing_checked IS NULL",
                aggregate_id,
            )
        else:
            owner, created, last = fields
            status = await pool.execute(
                "UPDATE aggregates SET owner_id = $2, created_at = $3, updated_at = COALESCE(updated_at, $4) "
                "WHERE id = $1 AND owner_id IS NULL AND listing_checked IS NULL",
                aggregate_id,
                owner,
                created,
                last,
            )
        return status.endswith(" 1")

    @staticmethod
    async def _edge_frame(conn: asyncpg.Connection, aggregate_id: str, order: str) -> Frame | None:
        body = await conn.fetchval(
            f"SELECT body FROM frames WHERE aggregate_id = $1 ORDER BY version {order}, seq {order} LIMIT 1",
            aggregate_id,
        )
        return None if body is None else FRAME_LIST.validate_json("[" + body + "]")[0]

    # --- OutboxStore port -------------------------------------------------------------------------

    async def claim_outbox(
        self, now: datetime, *, limit: int = 100, lease: timedelta = timedelta(minutes=5)
    ) -> list[OutboxEntry]:
        pool = await self.open()
        until = now + lease
        rows = await pool.fetch(
            """
            WITH ready AS (
                SELECT id FROM outbox WHERE claimed_until IS NULL OR claimed_until <= $1
                ORDER BY created_at, id LIMIT $2 FOR UPDATE SKIP LOCKED
            )
            UPDATE outbox o SET claimed_until = $3, attempts = o.attempts + 1 FROM ready WHERE o.id = ready.id
            RETURNING o.id, o.topic, o.key, o.aggregate_id, o.version, o.payload, o.created_at, o.attempts,
                      o.claimed_until
            """,
            now,
            limit,
            until,
        )
        entries = [
            OutboxEntry(
                id=row["id"],
                topic=row["topic"],
                key=row["key"],
                aggregate_id=row["aggregate_id"],
                version=row["version"],
                payload=json.loads(row["payload"]),
                created_at=row["created_at"],
                attempts=row["attempts"],
                claimed_until=row["claimed_until"],
            )
            for row in rows
        ]
        # UPDATE ... RETURNING does not keep the CTE's order; "C" collation on id makes this sort agree with it.
        return sorted(entries, key=lambda e: (e.created_at, e.id))

    async def mark_outbox_done(self, entry_ids: list[str]) -> None:
        pool = await self.open()
        await pool.execute("DELETE FROM outbox WHERE id = ANY($1::text[])", list(entry_ids))

    # --- retention --------------------------------------------------------------------------------

    async def compact(self, aggregate_id: str, through_version: int) -> None:
        """Drop frames with version <= through_version, as a retention job would. `read_frames` then answers
        None for any `since_version` below the new floor."""
        pool = await self.open()
        await pool.execute(
            "DELETE FROM frames WHERE aggregate_id = $1 AND version <= $2", aggregate_id, through_version
        )

    async def purge_expired_op_records(self, now: datetime) -> int:
        """Delete op records whose `expires_at` has passed; returns how many. Optional housekeeping: expired
        records are already invisible to `get_op_record` and reclaimable by `commit`."""
        pool = await self.open()
        status = await pool.execute("DELETE FROM op_records WHERE expires_at <= $1", now)
        return int(status.rsplit(" ", 1)[1])

    # --- test hooks -------------------------------------------------------------------------------

    def run_before_next_commit(self, action: Callable[[], Awaitable[object]]) -> None:
        """Simulate another writer winning the race: `action` runs after the next commit's caller has loaded
        and applied, but before its transaction starts, so that commit's CAS loses (as `InMemoryStore`)."""
        self._before_commit.append(action)

    # --- internals --------------------------------------------------------------------------------

    @staticmethod
    async def _commit(conn: asyncpg.Connection, c: Commit) -> None:
        r = c.op_record
        if r is not None:
            # D8, checked before the CAS: the (key, op_id) primary key makes this upsert the uniqueness check. It
            # only overwrites a held record that had expired by the time this one was made; a live record (or a
            # new record without created_at) leaves the row alone, RETURNING nothing, and the commit is refused.
            claimed = await conn.fetchval(
                """
                INSERT INTO op_records AS held (key, op_id, fingerprint, result, expires_at, created_at)
                VALUES ($1, $2, $3, $4::jsonb, $5, $6)
                ON CONFLICT (key, op_id) DO UPDATE SET fingerprint = excluded.fingerprint,
                    result = excluded.result, expires_at = excluded.expires_at, created_at = excluded.created_at
                WHERE excluded.created_at IS NOT NULL AND held.expires_at <= excluded.created_at
                RETURNING true
                """,
                r.key,
                r.op_id,
                r.fingerprint,
                json.dumps(r.result),
                r.expires_at,
                r.created_at,
            )
            if not claimed:
                raise OpRecordTakenError(f"op_id {r.op_id} is already recorded under {r.key}")

        state = json.dumps(c.state)
        if c.expected_version is None:
            landed = await conn.fetchval(
                "INSERT INTO aggregates (id, type, scope_id, version, state, owner_id, created_at, updated_at) "
                "VALUES ($1, $2, $3, $4, $5::jsonb, $6, $7, $7) ON CONFLICT (id) DO NOTHING RETURNING true",
                c.aggregate_id,
                c.aggregate_type,
                c.scope_id,
                c.new_version,
                state,
                c.owner_id,
                c.at,
            )
        else:
            landed = await conn.fetchval(
                "UPDATE aggregates SET type = $2, scope_id = $3, version = $4, state = $5::jsonb, "
                "updated_at = COALESCE($7, updated_at) "
                "WHERE id = $1 AND version = $6 RETURNING true",
                c.aggregate_id,
                c.aggregate_type,
                c.scope_id,
                c.new_version,
                state,
                c.expected_version,
                c.at,
            )
        if not landed:
            current = await conn.fetchval("SELECT version FROM aggregates WHERE id = $1", c.aggregate_id)
            raise VersionConflictError(
                f"aggregate {c.aggregate_id} is at version {current}, expected {c.expected_version}",
                current_version=current,
            )

        if c.frames:
            await conn.executemany(
                "INSERT INTO frames (aggregate_id, version, seq, item_id, body) VALUES ($1, $2, $3, $4, $5::jsonb)",
                [
                    (c.aggregate_id, f.version, f.seq, getattr(f, "item_id", None), f.model_dump_json())
                    for f in c.frames
                ],
            )
        if c.outbox:
            await conn.executemany(
                "INSERT INTO outbox (id, topic, key, aggregate_id, version, payload, created_at, attempts, "
                "claimed_until) VALUES ($1, $2, $3, $4, $5, $6::jsonb, $7, $8, $9)",
                [
                    (
                        e.id,
                        e.topic,
                        e.key,
                        e.aggregate_id,
                        e.version,
                        json.dumps(e.payload),
                        e.created_at,
                        e.attempts,
                        e.claimed_until,
                    )
                    for e in c.outbox
                ],
            )

    @staticmethod
    async def _frames(conn: asyncpg.Connection, sql: str, *args: Any) -> list[Frame]:
        rows = await conn.fetch(sql, *args)
        return FRAME_LIST.validate_json("[" + ",".join(row["body"] for row in rows) + "]")
