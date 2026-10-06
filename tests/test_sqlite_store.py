"""SqliteStore specifics beyond the shared contract: durability, races, atomicity, end to end."""

from __future__ import annotations

import asyncio
import sqlite3
import threading
import time
from datetime import UTC, datetime

import pytest

from domain_state.errors import VersionConflictError
from domain_state.ports import AllowAllAuthorizer
from domain_state.service import DomainService
from domain_state.stores import sqlite as sqlite_module
from domain_state.stores.sqlite import SqliteStore
from examples import estimate_domain
from tests.conftest import OWNER, FakeClock, ctx
from tests.test_store_contract import _commit, _frame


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


async def test_an_outbox_table_from_before_dead_letters_is_migrated_in_place(tmp_path):
    path = str(tmp_path / "old.db")
    old = sqlite3.connect(path)
    old.execute(
        "CREATE TABLE outbox (id TEXT PRIMARY KEY, topic TEXT NOT NULL, key TEXT NOT NULL, aggregate_id TEXT NOT NULL,"
        " version INTEGER NOT NULL, payload TEXT NOT NULL, created_at TEXT NOT NULL,"
        " attempts INTEGER NOT NULL DEFAULT 0, claimed_until TEXT)"
    )
    old.execute(
        "INSERT INTO outbox VALUES ('e1', 't', 'k', 'a1', 1, '{}', '2026-09-26T00:00:00.000000+00:00', 2, NULL)"
    )
    old.commit()
    old.close()

    store = SqliteStore(path)
    SqliteStore(path).close()  # reopening an already-migrated file is a no-op
    [entry] = await store.claim_outbox(datetime(2026, 9, 27, tzinfo=UTC))
    assert (entry.id, entry.attempts, entry.last_error) == ("e1", 3, None)
    await store.record_outbox_failures({"e1": "boom"})
    assert await store.park_exhausted_outbox(datetime(2026, 9, 28, tzinfo=UTC), 3) == ["e1"]
    assert [d.last_error for d in await store.dead_outbox()] == ["boom"]


def test_two_processes_migrating_one_old_file_both_open(tmp_path):
    """Two processes opening a pre-dead-letter file at once: both may see `last_error` missing, and the second
    `ALTER TABLE ... ADD COLUMN` would fail with "duplicate column name" and take its process down."""
    path = str(tmp_path / "old.db")
    old = sqlite3.connect(path)
    old.execute("PRAGMA journal_mode=WAL")
    old.execute(
        "CREATE TABLE outbox (id TEXT PRIMARY KEY, topic TEXT NOT NULL, key TEXT NOT NULL, aggregate_id TEXT NOT NULL,"
        " version INTEGER NOT NULL, payload TEXT NOT NULL, created_at TEXT NOT NULL,"
        " attempts INTEGER NOT NULL DEFAULT 0, claimed_until TEXT)"
    )
    old.commit()
    old.close()
    # The other process has run the schema script (a no-op for the old `outbox`) and is about to add the column.
    other = sqlite3.connect(path, isolation_level=None)
    other.executescript(sqlite_module._SCHEMA)
    other.execute("BEGIN IMMEDIATE")

    errors: list[BaseException] = []

    def open_store() -> None:
        try:
            SqliteStore(path).close()
        except BaseException as exc:  # noqa: BLE001 - the test reports it
            errors.append(exc)

    racer = threading.Thread(target=open_store)
    racer.start()
    time.sleep(0.5)  # the racer has read the old columns and is waiting for the write lock
    other.execute("ALTER TABLE outbox ADD COLUMN last_error TEXT")
    other.execute("COMMIT")
    racer.join(timeout=30)
    other.close()
    assert errors == []
    columns = {row[1] for row in sqlite3.connect(path).execute("PRAGMA table_info(outbox)")}
    assert "last_error" in columns
