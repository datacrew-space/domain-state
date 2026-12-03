"""PostgresStore specifics beyond the shared contract: durability, races between separate connection pools
(as between two app processes), outbox lease contention, atomicity, op-record housekeeping, end to end.

Skipped with a reason unless `DOMAIN_STATE_TEST_POSTGRES_DSN` points at a reachable server (tests/postgres_support.py).
"""

from __future__ import annotations

import asyncio
from datetime import timedelta

import asyncpg
import pytest

from domain_state.errors import OpRecordTakenError, VersionConflictError
from domain_state.ports import AllowAllAuthorizer
from domain_state.service import DomainService
from domain_state.stores.postgres import PostgresStore
from examples import estimate_domain
from tests.conftest import OWNER, FakeClock, ctx
from tests.postgres_support import DSN, fresh_schema, needs_postgres, postgres_store
from tests.test_store_contract import NOW, _commit, _create_with_record, _entry, _frame, _listed_commit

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


async def test_a_schema_made_before_listing_opens_keeps_its_rows_and_gains_the_columns_and_index():
    schema = fresh_schema()
    conn = await asyncpg.connect(DSN)
    try:
        await conn.execute(f'CREATE SCHEMA "{schema}"')
        await conn.execute(
            f'CREATE TABLE "{schema}".aggregates (id TEXT PRIMARY KEY, type TEXT NOT NULL, scope_id TEXT, '
            "version BIGINT NOT NULL, state JSONB NOT NULL)"
        )
        await conn.execute(
            f"INSERT INTO \"{schema}\".aggregates VALUES ('old', 'thing', NULL, 1, '{{\"id\": \"old\"}}')"
        )
    finally:
        await conn.close()
    async with postgres_store(schema) as store:
        assert (await store.load("old")).state == {"id": "old"}
        await store.commit(_listed_commit("fresh", "u1", 1))
        assert [r.id for r in await store.list_owned("u1", ["thing"], limit=10)] == ["fresh"]
        assert (await store.backfill_listing()).skipped_sample == ["old"]
        pool = await store.open()
        indexes = {
            r["indexname"] for r in await pool.fetch("SELECT indexname FROM pg_indexes WHERE schemaname = $1", schema)
        }
        assert "aggregates_by_owner" in indexes
