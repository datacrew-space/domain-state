"""PostgresStore specifics beyond the shared contract: durability, races between separate connection pools
(as between two app processes), outbox lease contention, atomicity, op-record housekeeping, end to end.

Skipped with a reason unless `DOMAIN_STATE_TEST_POSTGRES_DSN` points at a reachable server (tests/postgres_support.py).
"""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest

asyncpg = pytest.importorskip("asyncpg")

from domain_state.errors import OpRecordTakenError, VersionConflictError
from domain_state.ports import AllowAllAuthorizer
from domain_state.service import DomainService
from domain_state.stores.postgres import PostgresStore
from examples import estimate_domain
from tests.conftest import OWNER, FakeClock, ctx
from tests.postgres_support import DSN, fresh_schema, needs_postgres, postgres_store
from tests.test_store_contract import NOW, _commit, _create_with_record, _entry, _frame

pytestmark = [needs_postgres, pytest.mark.postgres]


async def test_state_frames_and_op_records_survive_reopening():
    schema = fresh_schema()
    async with postgres_store(schema) as first:
        await first.commit(_commit(None, 1, op_id="k"))
        await first.commit(_commit(1, 2))
        await first.close()

        second = PostgresStore(DSN, schema=schema)
        try:
            assert (await second.load("a1")).version == 2
            assert [f.version for f in await second.read_frames("a1", 0)] == [1, 2]
            assert (await second.get_op_record("a1", "k", NOW)).op_id == "k"
        finally:
            await second.close()


async def test_racing_commits_from_two_pools_have_exactly_one_winner():
    schema = fresh_schema()
    async with postgres_store(schema) as one, postgres_store(schema) as two:
        await one.commit(_commit(None, 1))
        results = await asyncio.gather(
            one.commit(_commit(1, 2, frames=[_frame(2, item_id="x")])),
            two.commit(_commit(1, 2, frames=[_frame(2, item_id="y")])),
            return_exceptions=True,
        )
        assert sorted(type(r).__name__ for r in results) == ["NoneType", "VersionConflictError"]
        assert (await one.load("a1")).version == 2
        assert len(await two.history("a1")) == 2


async def test_racing_creates_with_one_op_id_from_two_pools_land_once():
    """Finding 1 across processes: two minted ids, one op_id; the op-record key refuses the second."""
    schema = fresh_schema()
    async with postgres_store(schema) as one, postgres_store(schema) as two:
        results = await asyncio.gather(
            one.commit(_create_with_record("a1", "tool-call-1")),
            two.commit(_create_with_record("a2", "tool-call-1")),
            return_exceptions=True,
        )
        assert sorted(type(r).__name__ for r in results) == ["NoneType", "OpRecordTakenError"]
        landed = [a for a in ("a1", "a2") if await one.load(a) is not None]
        assert len(landed) == 1
        record = await two.get_op_record("create:thing:s:u1", "tool-call-1", NOW)
        assert record.result == {"aggregate_id": landed[0]}


async def test_op_record_collision_is_reported_before_the_version_check():
    async with postgres_store() as store:
        await store.commit(_create_with_record("a1", "tool-call-1"))
        with pytest.raises(OpRecordTakenError):
            await store.commit(_create_with_record("a1", "tool-call-1"))  # also a version conflict


async def test_two_relays_never_claim_the_same_entry_within_a_lease():
    schema = fresh_schema()
    async with postgres_store(schema) as one, postgres_store(schema) as two:
        commit = _commit(None, 1)
        commit.outbox = [_entry(f"e{i:02d}", i) for i in range(40)]
        await one.commit(commit)
        claims = await asyncio.gather(*[s.claim_outbox(NOW, limit=7) for s in (one, two, one, two, one, two, one)])
        ids = [e.id for batch in claims for e in batch]
        assert len(ids) == len(set(ids)) == 40


async def test_a_failing_frame_insert_leaves_no_partial_state():
    async with postgres_store() as store:
        await store.commit(_commit(None, 1))
        bad = _commit(1, 2, op_id="partial", frames=[_frame(2, 0), _frame(2, 0)])  # duplicate (version, seq)
        bad.outbox = [_entry("orphan")]
        with pytest.raises(Exception, match="duplicate key"):
            await store.commit(bad)
        assert (await store.load("a1")).version == 1
        assert await store.get_op_record("a1", "partial", NOW) is None
        assert [f.version for f in await store.history("a1")] == [1]
        assert await store.claim_outbox(NOW) == []


async def test_purging_expired_op_records_keeps_live_ones():
    async with postgres_store() as store:
        await store.commit(_commit(None, 1, op_id="old"))  # expires NOW + 1h
        await store.commit(_create_with_record("b1", "fresh", made_at=NOW + timedelta(hours=2)))
        assert await store.purge_expired_op_records(NOW + timedelta(hours=2)) == 1
        assert await store.get_op_record("create:thing:s:u1", "fresh", NOW + timedelta(hours=2)) is not None


async def test_a_losing_cas_reports_the_current_version():
    async with postgres_store() as store:
        await store.commit(_commit(None, 1))
        await store.commit(_commit(1, 2))
        with pytest.raises(VersionConflictError) as caught:
            await store.commit(_commit(1, 2))
        assert caught.value.current_version == 2


def test_an_unsafe_schema_name_is_refused():
    with pytest.raises(ValueError, match="schema"):
        PostgresStore("postgresql://unused", schema='x"; DROP TABLE aggregates; --')


async def test_estimate_example_runs_end_to_end_on_postgres():
    async with postgres_store() as store:
        service = DomainService(estimate_domain.domain, store, AllowAllAuthorizer(), clock=FakeClock())
        aid = (await service.create("estimate", {"title": "Kitchen"}, ctx())).aggregate_id
        await service.create_item(
            "estimate", aid, "line_items", {"title": "Tile", "quantity": 2, "cost": {"material": 10, "labor": 5}}, ctx()
        )
        await service.create_item("estimate", aid, "line_items", {"title": "Grout", "cost": {"material": 4}}, ctx())
        read = await service.get("estimate", aid, OWNER)
        assert read.aggregate["total"] == 34.0
        assert read.version == 3


async def test_an_outbox_table_from_before_dead_letters_is_migrated_in_place():
    schema = fresh_schema()
    conn = await asyncpg.connect(DSN)
    try:
        await conn.execute(f'CREATE SCHEMA "{schema}"')
        await conn.execute(
            f'CREATE TABLE "{schema}".outbox (id TEXT COLLATE "C" PRIMARY KEY, topic TEXT NOT NULL, key TEXT NOT NULL,'
            " aggregate_id TEXT NOT NULL, version BIGINT NOT NULL, payload JSONB NOT NULL,"
            " created_at TIMESTAMPTZ NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, claimed_until TIMESTAMPTZ)"
        )
        await conn.execute(
            f"INSERT INTO \"{schema}\".outbox VALUES ('e1', 't', 'k', 'a1', 1, '{{}}', '2026-09-26', 2, NULL)"
        )
    finally:
        await conn.close()
    async with postgres_store(schema) as store:
        [entry] = await store.claim_outbox(NOW + timedelta(days=1))
        assert (entry.id, entry.attempts, entry.last_error) == ("e1", 3, None)
        await store.record_outbox_failures({"e1": "boom"})
        assert await store.park_exhausted_outbox(NOW + timedelta(days=2), 3) == ["e1"]
        assert [d.last_error for d in await store.dead_outbox()] == ["boom"]


async def test_a_parking_relay_and_a_claiming_relay_never_both_take_a_row():
    schema = fresh_schema()
    async with postgres_store(schema) as one, postgres_store(schema) as two:
        commit = _commit(None, 1)
        commit.outbox = [_entry(f"e{i:02d}", i) for i in range(30)]
        await one.commit(commit)
        await one.claim_outbox(NOW, limit=30, lease=timedelta(minutes=1))  # all at attempts 1, then lease ends
        later = NOW + timedelta(minutes=2)
        claimed, parked = await asyncio.gather(two.claim_outbox(later, limit=30), one.park_exhausted_outbox(later, 1))
        assert {e.id for e in claimed}.isdisjoint(parked)
        assert len(claimed) + len(parked) == 30


async def test_opening_an_already_migrated_store_does_not_lock_the_outbox():
    """`ensure_schema` runs on every process start. Once `last_error` exists it must not take the ACCESS EXCLUSIVE
    lock an `ALTER TABLE` takes even with IF NOT EXISTS: waiting for it would queue every outbox read and write
    behind any open transaction that touched the table."""
    schema = fresh_schema()
    async with postgres_store(schema) as first:
        await first.open()
        reader = await asyncpg.connect(DSN, server_settings={"search_path": f'"{schema}"'})
        try:
            tx = reader.transaction()
            await tx.start()
            await reader.fetch("SELECT id FROM outbox")  # holds ACCESS SHARE on outbox until the transaction ends
            second = PostgresStore(DSN, schema=schema, server_settings={"lock_timeout": "2s"})
            try:
                await asyncio.wait_for(second.open(), timeout=10)
            finally:
                await second.close()
                await tx.rollback()
        finally:
            await reader.close()
