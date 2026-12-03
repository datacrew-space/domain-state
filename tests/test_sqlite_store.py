"""SqliteStore specifics beyond the shared contract: durability, races, atomicity, end to end."""

from __future__ import annotations

import asyncio
import sqlite3

import pytest

from domain_state.errors import VersionConflictError
from domain_state.ports import AllowAllAuthorizer
from domain_state.service import DomainService
from domain_state.stores.sqlite import SqliteStore
from examples import estimate_domain
from tests.conftest import OWNER, FakeClock, ctx
from tests.test_store_contract import _commit, _frame, _listed_commit


@pytest.fixture
def db_path(tmp_path) -> str:
    return str(tmp_path / "state.db")


async def test_state_frames_and_op_records_survive_reopening_the_file(db_path):
    first = SqliteStore(db_path)
    await first.commit(_commit(None, 1, op_id="k"))
    await first.commit(_commit(1, 2))
    first.close()

    second = SqliteStore(db_path)
    assert (await second.load("a1")).version == 2
    assert [f.version for f in await second.read_frames("a1", 0)] == [1, 2]
    assert (
        await second.get_op_record("a1", "k", _commit(None, 1, op_id="k").op_record.expires_at.replace(year=2000))
    ).op_id == "k"


async def test_racing_commits_on_one_version_have_exactly_one_winner(db_path):
    store = SqliteStore(db_path)
    await store.commit(_commit(None, 1))
    results = await asyncio.gather(
        store.commit(_commit(1, 2, frames=[_frame(2, item_id="x")])),
        store.commit(_commit(1, 2, frames=[_frame(2, item_id="y")])),
        return_exceptions=True,
    )
    assert sorted(type(r).__name__ for r in results) == ["NoneType", "VersionConflictError"]
    assert (await store.load("a1")).version == 2
    assert len(await store.history("a1")) == 2


async def test_racing_creates_have_exactly_one_winner(db_path):
    store = SqliteStore(db_path)
    results = await asyncio.gather(
        store.commit(_commit(None, 1, op_id="a")), store.commit(_commit(None, 1, op_id="b")), return_exceptions=True
    )
    assert sum(isinstance(r, VersionConflictError) for r in results) == 1


async def test_a_failing_frame_insert_leaves_no_partial_state(db_path):
    store = SqliteStore(db_path)
    await store.commit(_commit(None, 1))
    bad = _commit(1, 2, op_id="partial", frames=[_frame(2, 0), _frame(2, 0)])  # duplicate (version, seq)
    with pytest.raises(sqlite3.IntegrityError):
        await store.commit(bad)
    assert (await store.load("a1")).version == 1
    assert await store.get_op_record("a1", "partial", bad.op_record.expires_at.replace(year=2000)) is None
    assert [f.version for f in await store.history("a1")] == [1]


async def test_estimate_example_runs_end_to_end_on_sqlite(db_path):
    clock = FakeClock()
    service = DomainService(estimate_domain.domain, SqliteStore(db_path), AllowAllAuthorizer(), clock=clock)
    created = await service.create("estimate", {"title": "Kitchen"}, ctx())
    aid = created.aggregate_id
    await service.create_item(
        "estimate", aid, "line_items", {"title": "Tile", "quantity": 2, "cost": {"material": 10, "labor": 5}}, ctx()
    )
    await service.create_item("estimate", aid, "line_items", {"title": "Grout", "cost": {"material": 4}}, ctx())

    reopened = DomainService(estimate_domain.domain, SqliteStore(db_path), AllowAllAuthorizer(), clock=clock)
    read = await reopened.get("estimate", aid, OWNER)
    assert read.aggregate["total"] == 34.0
    assert read.version == 3


OLD_AGGREGATES = (
    "CREATE TABLE aggregates (id TEXT PRIMARY KEY, type TEXT NOT NULL, scope_id TEXT, version INTEGER NOT NULL, "
    "state TEXT NOT NULL)"
)


async def test_a_file_made_before_listing_opens_keeps_its_rows_and_lists_them_after_backfill(db_path):
    """The schema as the last release made it: no owner or time columns. Opening adds them; nothing is lost."""
    old = sqlite3.connect(db_path)
    old.execute(OLD_AGGREGATES)
    old.execute("INSERT INTO aggregates VALUES ('old', 'thing', NULL, 1, '{\"id\": \"old\"}')")
    old.commit()
    old.close()

    store = SqliteStore(db_path)
    try:
        assert (await store.load("old")).state == {"id": "old"}
        assert await store.list_owned("u1", ["thing"], limit=10) == []
        await store.commit(_listed_commit("fresh", "u1", 1))
        assert [r.id for r in await store.list_owned("u1", ["thing"], limit=10)] == ["fresh"]
        assert (await store.backfill_listing()).skipped_sample == ["old"]  # no creation frame was ever written for it
    finally:
        store.close()
    reopened = SqliteStore(db_path)  # opening twice is harmless
    reopened.close()
