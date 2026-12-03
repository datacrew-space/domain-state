"""The Store and OutboxStore port contract (D1, D8, R18, R32, R36), run against every adapter.

Written against the `store` fixture only; the fixture below runs every test against each adapter.
"""

from __future__ import annotations

import inspect
from datetime import UTC, datetime, timedelta

import pytest

from domain_state.errors import OpRecordTakenError, VersionConflictError
from domain_state.frames import AggregateCreated, ItemCreated
from domain_state.ports import (
    Commit,
    ListingStore,
    ListPosition,
    OpRecord,
    OutboxEntry,
    OutboxStore,
    Store,
)
from domain_state.stores._listing import BACKFILL_BATCH, SKIPPED_SAMPLE
from domain_state.stores.memory import InMemoryStore
from domain_state.stores.sqlite import SqliteStore
from domain_state.types import ActorKind, ActorRef
from tests.mongo_support import MONGO, mongo_store
from tests.postgres_support import POSTGRES, postgres_store

NOW = datetime(2026, 9, 26, tzinfo=UTC)
ACTOR = ActorRef(actor_id="u1", actor_kind=ActorKind.human, role="owner")


@pytest.fixture(params=["memory", "sqlite", POSTGRES, MONGO])
async def store(request, tmp_path):
    if request.param == "postgres":
        async with postgres_store() as pg:
            yield pg
    elif request.param == "mongo":
        async with mongo_store() as mongo:
            yield mongo
    elif request.param == "memory":
        yield InMemoryStore()
    else:
        yield SqliteStore(str(tmp_path / "state.db"))


async def _compact(store, aggregate_id: str, through_version: int) -> None:
    """`compact` is a sync test hook on the in-process stores and a coroutine on PostgresStore and MongoStore."""
    done = store.compact(aggregate_id, through_version=through_version)
    if inspect.isawaitable(done):
        await done


def _frame(version: int, seq: int = 0, item_id: str = "i1") -> ItemCreated:
    return ItemCreated(
        aggregate_id="a1",
        version=version,
        seq=seq,
        op_id=f"op{version}",
        actor=ACTOR,
        ai_assisted=False,
        collection="things",
        item_id=item_id,
        after={"id": item_id},
        at=NOW,
    )


def _commit(expected: int | None, new: int, *, op_id: str | None = None, frames=None) -> Commit:
    record = None
    if op_id is not None:
        record = OpRecord(
            key="a1", op_id=op_id, fingerprint="f", result={"version": new}, expires_at=NOW + timedelta(hours=1)
        )
    return Commit(
        aggregate_id="a1",
        aggregate_type="thing",
        scope_id="s",
        expected_version=expected,
        new_version=new,
        state={"n": new},
        frames=frames if frames is not None else [_frame(new)],
        op_record=record,
    )


def test_store_satisfies_the_port(store):
    assert isinstance(store, Store)


async def test_commit_then_load(store):
    await store.commit(_commit(None, 1))
    loaded = await store.load("a1")
    assert (loaded.version, loaded.state, loaded.scope_id, loaded.type) == (1, {"n": 1}, "s", "thing")
    assert await store.load("missing") is None


async def test_cas_rejects_a_stale_expected_version_and_writes_nothing(store):
    await store.commit(_commit(None, 1))
    await store.commit(_commit(1, 2))
    with pytest.raises(VersionConflictError):
        await store.commit(_commit(1, 2, op_id="late", frames=[_frame(2, item_id="x")]))
    assert (await store.load("a1")).version == 2
    assert await store.get_op_record("a1", "late", NOW) is None
    assert [f.item_id for f in await store.history("a1")] == ["i1", "i1"]


async def test_create_conflicts_if_the_aggregate_exists(store):
    await store.commit(_commit(None, 1))
    with pytest.raises(VersionConflictError):
        await store.commit(_commit(None, 1))


async def test_op_records_are_written_with_the_commit_and_expire(store):
    await store.commit(_commit(None, 1, op_id="k"))
    assert (await store.get_op_record("a1", "k", NOW)).result == {"version": 1}
    assert await store.get_op_record("a1", "k", NOW + timedelta(hours=2)) is None


def _create_with_record(aggregate_id: str, op_id: str, *, made_at: datetime = NOW) -> Commit:
    """A create commit for `aggregate_id` whose op record is keyed like an aggregate create (not by the id)."""
    record = OpRecord(
        key="create:thing:s:u1",
        op_id=op_id,
        fingerprint="f",
        result={"aggregate_id": aggregate_id},
        created_at=made_at,
        expires_at=made_at + timedelta(hours=1),
    )
    return Commit(
        aggregate_id=aggregate_id,
        aggregate_type="thing",
        scope_id="s",
        expected_version=None,
        new_version=1,
        state={"n": 1},
        frames=[],
        op_record=record,
    )


async def test_a_second_commit_claiming_a_live_op_record_is_refused_and_writes_nothing(store):
    """Finding 1: op-record uniqueness is the store's atomic check, so two racing creates with one op_id (two
    different minted aggregate ids) cannot both land."""
    await store.commit(_create_with_record("a1", "tool-call-1"))
    with pytest.raises(OpRecordTakenError):
        await store.commit(_create_with_record("a2", "tool-call-1"))
    assert await store.load("a2") is None
    assert (await store.get_op_record("create:thing:s:u1", "tool-call-1", NOW)).result == {"aggregate_id": "a1"}


async def test_an_expired_op_record_may_be_claimed_again(store):
    await store.commit(_create_with_record("a1", "tool-call-1"))
    later = NOW + timedelta(hours=2)
    await store.commit(_create_with_record("a2", "tool-call-1", made_at=later))
    assert (await store.get_op_record("create:thing:s:u1", "tool-call-1", later)).result == {"aggregate_id": "a2"}


async def test_read_frames_since_and_history_by_item(store):
    await store.commit(_commit(None, 1))
    await store.commit(_commit(1, 2, frames=[_frame(2, 0, "i2"), _frame(2, 1, "i3")]))
    assert [(f.version, f.seq) for f in await store.read_frames("a1", 1)] == [(2, 0), (2, 1)]
    assert [f.item_id for f in await store.history("a1", "i3")] == ["i3"]


def _entry(entry_id: str, created_offset: int = 0) -> OutboxEntry:
    return OutboxEntry(
        id=entry_id,
        topic="frames",
        key=f"k-{entry_id}",
        aggregate_id="a1",
        version=1,
        payload={"n": entry_id},
        created_at=NOW + timedelta(seconds=created_offset),
    )


def test_store_is_an_outbox_store(store):
    assert isinstance(store, OutboxStore)


async def test_outbox_entries_are_written_with_the_commit_and_claimed_oldest_first(store):
    commit = _commit(None, 1)
    commit.outbox = [_entry("e2", 2), _entry("e1", 1)]
    await store.commit(commit)
    claimed = await store.claim_outbox(NOW, lease=timedelta(minutes=1))
    assert [(e.id, e.key, e.payload, e.attempts) for e in claimed] == [
        ("e1", "k-e1", {"n": "e1"}, 1),
        ("e2", "k-e2", {"n": "e2"}, 1),
    ]
    assert claimed[0].claimed_until == NOW + timedelta(minutes=1)
    assert claimed[0].created_at == NOW + timedelta(seconds=1)


async def test_a_claimed_entry_is_leased_then_claimable_again(store):
    commit = _commit(None, 1)
    commit.outbox = [_entry("e1")]
    await store.commit(commit)
    assert len(await store.claim_outbox(NOW, lease=timedelta(minutes=1))) == 1
    assert await store.claim_outbox(NOW + timedelta(seconds=30)) == []
    again = await store.claim_outbox(NOW + timedelta(minutes=2), limit=10)
    assert [(e.id, e.attempts) for e in again] == [("e1", 2)]


async def test_claim_honours_the_limit(store):
    commit = _commit(None, 1)
    commit.outbox = [_entry(f"e{i}", i) for i in range(3)]
    await store.commit(commit)
    assert [e.id for e in await store.claim_outbox(NOW, limit=2)] == ["e0", "e1"]
    assert [e.id for e in await store.claim_outbox(NOW, limit=2)] == ["e2"]


async def test_mark_outbox_done_removes_entries_and_ignores_unknown_ids(store):
    commit = _commit(None, 1)
    commit.outbox = [_entry("e1"), _entry("e2", 1)]
    await store.commit(commit)
    await store.mark_outbox_done(["e1", "nope"])
    assert [e.id for e in await store.claim_outbox(NOW)] == ["e2"]


async def test_a_losing_commit_writes_no_outbox_entry(store):
    await store.commit(_commit(None, 1))
    late = _commit(None, 1)
    late.outbox = [_entry("lost")]
    with pytest.raises(VersionConflictError):
        await store.commit(late)
    assert await store.claim_outbox(NOW) == []


async def test_read_frames_answers_none_below_the_compaction_floor(store):
    await store.commit(_commit(None, 1))
    await store.commit(_commit(1, 2))
    await _compact(store, "a1", through_version=1)
    assert await store.read_frames("a1", 0) is None
    assert [f.version for f in await store.read_frames("a1", 1)] == [2]
    assert [f.version for f in await store.history("a1")] == [2]


# --- listing a person's own aggregates (ListingStore) --------------------------------------------------------


def _at(minutes: int) -> datetime:
    return NOW + timedelta(minutes=minutes)


def _listed_commit(
    aggregate_id: str,
    owner: str | None,
    minutes: int,
    *,
    kind: str = "thing",
    expected: int | None = None,
    version: int = 1,
) -> Commit:
    return Commit(
        aggregate_id=aggregate_id,
        aggregate_type=kind,
        scope_id=None,
        expected_version=expected,
        new_version=version,
        state={"id": aggregate_id, "n": version},
        frames=[],
        op_record=None,
        owner_id=owner,
        at=_at(minutes),
    )


def _created_frame(aggregate_id: str, actor: ActorRef, minutes: int, version: int = 1) -> AggregateCreated:
    return AggregateCreated(
        aggregate_id=aggregate_id,
        version=version,
        seq=0,
        op_id=f"c-{aggregate_id}",
        actor=actor,
        ai_assisted=False,
        after={"id": aggregate_id},
        at=_at(minutes),
    )


def test_store_is_a_listing_store(store):
    assert isinstance(store, ListingStore)


async def test_list_owned_returns_only_the_owners_rows_newest_activity_first(store):
    await store.commit(_listed_commit("a", "u1", 1))
    await store.commit(_listed_commit("b", "u1", 3))
    await store.commit(_listed_commit("c", "u2", 2))
    await store.commit(_listed_commit("d", "u1", 2))
    rows = await store.list_owned("u1", ["thing"], limit=10)
    assert [r.id for r in rows] == ["b", "d", "a"]
    assert (rows[0].created_at, rows[0].updated_at, rows[0].version, rows[0].type) == (_at(3), _at(3), 1, "thing")
    assert rows[0].state == {"id": "b", "n": 1}
    assert await store.list_owned("nobody", ["thing"], limit=10) == []
    assert [r.id for r in await store.list_owned("u2", ["thing"], limit=10)] == ["c"]


async def test_list_owned_filters_by_the_declared_kinds(store):
    await store.commit(_listed_commit("s1", "u1", 1, kind="session"))
    await store.commit(_listed_commit("d1", "u1", 2, kind="draft"))
    assert [r.id for r in await store.list_owned("u1", ["session"], limit=10)] == ["s1"]
    assert [r.id for r in await store.list_owned("u1", ["session", "draft"], limit=10)] == ["d1", "s1"]
    assert await store.list_owned("u1", [], limit=10) == []


async def test_list_owned_pages_by_position_and_ties_break_on_id(store):
    for name in ("a", "b", "c", "d", "e"):
        await store.commit(_listed_commit(name, "u1", 5))
    first = await store.list_owned("u1", ["thing"], limit=2)
    assert [r.id for r in first] == ["e", "d"]
    after = ListPosition(updated_at=first[-1].updated_at, id=first[-1].id)
    second = await store.list_owned("u1", ["thing"], limit=2, after=after)
    assert [r.id for r in second] == ["c", "b"]
    after = ListPosition(updated_at=second[-1].updated_at, id=second[-1].id)
    assert [r.id for r in await store.list_owned("u1", ["thing"], limit=2, after=after)] == ["a"]


async def test_a_write_between_pages_moves_the_row_without_repeating_or_dropping_the_others(store):
    for minutes, name in enumerate(("a", "b", "c", "d"), start=1):
        await store.commit(_listed_commit(name, "u1", minutes))
    first = await store.list_owned("u1", ["thing"], limit=2)
    assert [r.id for r in first] == ["d", "c"]
    await store.commit(_listed_commit("d", "u1", 10, expected=1, version=2))
    after = ListPosition(updated_at=first[-1].updated_at, id=first[-1].id)
    assert [r.id for r in await store.list_owned("u1", ["thing"], limit=5, after=after)] == ["b", "a"]
    assert [r.id for r in await store.list_owned("u1", ["thing"], limit=5)] == ["d", "c", "b", "a"]


async def test_a_later_commit_moves_updated_at_but_never_the_owner_or_created_at(store):
    await store.commit(_listed_commit("a", "u1", 1))
    await store.commit(_listed_commit("a", "u2", 9, expected=1, version=2))
    await store.commit(_listed_commit("a", None, 10, expected=2, version=3))
    (row,) = await store.list_owned("u1", ["thing"], limit=10)
    assert (row.version, row.created_at, row.updated_at) == (3, _at(1), _at(10))
    assert await store.list_owned("u2", ["thing"], limit=10) == []


async def test_a_row_with_no_owner_is_never_listed(store):
    await store.commit(_listed_commit("a", None, 1))
    assert await store.list_owned("u1", ["thing"], limit=10) == []
    assert await store.list_owned("", ["thing"], limit=10) == []


async def test_backfill_gives_pre_listing_rows_an_owner_from_their_creation_frame(store):
    human = ActorRef(actor_id="u1", actor_kind=ActorKind.human, role="owner")
    agent = ActorRef(actor_id="agent-1", actor_kind=ActorKind.agent, role="agent:author")
    legacy = Commit(
        aggregate_id="old",
        aggregate_type="thing",
        scope_id=None,
        expected_version=None,
        new_version=1,
        state={"id": "old"},
        frames=[_created_frame("old", human, 1)],
        op_record=None,
    )
    await store.commit(legacy)
    await store.commit(
        legacy.model_copy(
            update={
                "aggregate_id": "robot",
                "state": {"id": "robot"},
                "frames": [_created_frame("robot", agent, 1)],
            }
        )
    )
    await store.commit(
        legacy.model_copy(update={"aggregate_id": "gone", "state": {"id": "gone"}, "frames": [_item_frame("gone")]})
    )
    assert await store.list_owned("u1", ["thing"], limit=10) == []
    report = await store.backfill_listing()
    assert report.updated == 1
    assert report.skipped == 2
    assert sorted(report.skipped_sample) == ["gone", "robot"]
    (row,) = await store.list_owned("u1", ["thing"], limit=10)
    assert (row.id, row.created_at, row.updated_at) == ("old", _at(1), _at(1))
    again = await store.backfill_listing()
    assert again.updated == 0
    assert [r.id for r in await store.list_owned("u1", ["thing"], limit=10)] == ["old"]


def _item_frame(aggregate_id: str) -> ItemCreated:
    return _frame(2, item_id="x").model_copy(update={"aggregate_id": aggregate_id})


async def test_backfill_leaves_an_owned_row_alone(store):
    await store.commit(_listed_commit("a", "u1", 1))
    other = ActorRef(actor_id="u9", actor_kind=ActorKind.human, role="owner")
    await store.commit(
        _listed_commit("a", "u1", 2, expected=1, version=2).model_copy(
            update={"frames": [_created_frame("a", other, 7, 2)]}
        )
    )
    report = await store.backfill_listing()
    assert report.updated == 0
    (row,) = await store.list_owned("u1", ["thing"], limit=10)
    assert (row.created_at, row.updated_at) == (_at(1), _at(2))


async def test_a_commit_with_no_time_leaves_updated_at_where_it_was(store):
    await store.commit(_listed_commit("a", "u1", 3))
    await store.commit(_listed_commit("a", None, 9, expected=1, version=2).model_copy(update={"at": None}))
    (row,) = await store.list_owned("u1", ["thing"], limit=10)
    assert (row.version, row.created_at, row.updated_at) == (2, _at(3), _at(3))


async def test_a_pre_listing_row_written_after_the_upgrade_is_backfilled_without_moving_updated_at(store):
    """Written by an upgraded writer that did not know the owner: owner unset, `updated_at` set. Backfill gives it
    the owner and `created_at` from its creation frame and leaves the later `updated_at` alone."""
    human = ActorRef(actor_id="u1", actor_kind=ActorKind.human, role="owner")
    await store.commit(
        _listed_commit("a", None, 5).model_copy(update={"frames": [_created_frame("a", human, 1)]}),
    )
    assert await store.list_owned("u1", ["thing"], limit=10) == []
    report = await store.backfill_listing()
    assert (report.updated, report.skipped) == (1, 0)
    (row,) = await store.list_owned("u1", ["thing"], limit=10)
    assert (row.created_at, row.updated_at) == (_at(1), _at(5))


async def test_backfill_walks_every_batch_and_a_rerun_does_not_look_at_unplaceable_rows_again(store):
    human = ActorRef(actor_id="u1", actor_kind=ActorKind.human, role="owner")
    agent = ActorRef(actor_id="agent-1", actor_kind=ActorKind.agent, role="agent:author")
    total = BACKFILL_BATCH + 7
    for n in range(total):
        who = human if n % 10 else agent
        await store.commit(
            _listed_commit(f"r{n:04d}", None, 1).model_copy(update={"frames": [_created_frame(f"r{n:04d}", who, 1)]})
        )
    placeable = sum(1 for n in range(total) if n % 10)
    report = await store.backfill_listing()
    assert (report.updated, report.skipped) == (placeable, total - placeable)
    assert len(report.skipped_sample) == min(report.skipped, SKIPPED_SAMPLE)
    assert set(report.skipped_sample) <= {f"r{n:04d}" for n in range(total) if n % 10 == 0}
    again = await store.backfill_listing()
    assert (again.updated, again.skipped, again.skipped_sample) == (0, 0, [])
    rows, after = [], None
    while True:
        page = await store.list_owned("u1", ["thing"], limit=200, after=after)
        rows += page
        if len(page) < 200:
            break
        after = ListPosition(updated_at=page[-1].updated_at, id=page[-1].id)
    assert len(rows) == placeable
