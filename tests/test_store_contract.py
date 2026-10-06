"""The Store and OutboxStore port contract (D1, D8, R18, R32, R36), run against every adapter.

Written against the `store` fixture only; the fixture below runs every test against each adapter.
"""

from __future__ import annotations

import asyncio
import inspect
from datetime import UTC, datetime, timedelta

import pytest

from domain_state.errors import OpRecordTakenError, VersionConflictError
from domain_state.frames import ItemCreated
from domain_state.ports import Commit, OpRecord, OutboxEntry, OutboxStore, Store
from domain_state.stores.memory import InMemoryStore
from domain_state.stores.sqlite import SqliteStore
from domain_state.types import ActorKind, ActorRef
from tests.postgres_support import POSTGRES, postgres_store

NOW = datetime(2026, 9, 26, tzinfo=UTC)
ACTOR = ActorRef(actor_id="u1", actor_kind=ActorKind.human, role="owner")


@pytest.fixture(params=["memory", "sqlite", POSTGRES])
async def store(request, tmp_path):
    if request.param == "postgres":
        async with postgres_store() as pg:
            yield pg
    elif request.param == "memory":
        yield InMemoryStore()
    else:
        yield SqliteStore(str(tmp_path / "state.db"))


async def _compact(store, aggregate_id: str, through_version: int) -> None:
    """`compact` is a sync test hook on the in-process stores and a coroutine on PostgresStore."""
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


# --- claim exclusivity, attempt cap, dead letters (#26) ------------------------------------------------


async def _store_with_entries(store, *ids: str) -> None:
    commit = _commit(None, 1)
    commit.outbox = [_entry(i, n) for n, i in enumerate(ids)]
    await store.commit(commit)


async def test_two_concurrent_claims_of_one_row_deliver_it_once(store):
    await _store_with_entries(store, "e1")
    first, second = await asyncio.gather(store.claim_outbox(NOW), store.claim_outbox(NOW))
    assert sorted(len(b) for b in (first, second)) == [0, 1]


async def test_an_entry_committed_already_claimed_is_invisible_to_claim_until_its_lease_ends(store):
    commit = _commit(None, 1)
    entry = _entry("e1")
    entry.attempts, entry.claimed_until = 1, NOW + timedelta(minutes=5)
    commit.outbox = [entry]
    await store.commit(commit)
    assert await store.claim_outbox(NOW + timedelta(minutes=1)) == []
    again = await store.claim_outbox(NOW + timedelta(minutes=6))
    assert [(e.id, e.attempts) for e in again] == [("e1", 2)]


async def test_claim_skips_entries_at_the_attempt_cap(store):
    await _store_with_entries(store, "e1")
    assert len(await store.claim_outbox(NOW, lease=timedelta(minutes=1), max_attempts=1)) == 1
    assert await store.claim_outbox(NOW + timedelta(minutes=2), max_attempts=1) == []


async def test_exhausted_entries_move_to_dead_letters_with_their_last_error(store):
    await _store_with_entries(store, "e1", "e2")
    await store.claim_outbox(NOW, lease=timedelta(minutes=1), limit=1)  # e1: attempts 1
    await store.record_outbox_failures({"e1": "ConnectionError: broker down", "gone": "ignored"})
    assert await store.park_exhausted_outbox(NOW, 1) == []  # e1 is still leased: it may be in flight
    assert await store.park_exhausted_outbox(NOW + timedelta(minutes=2), 1) == ["e1"]
    dead = await store.dead_outbox()
    assert [(d.id, d.key, d.payload, d.attempts, d.last_error) for d in dead] == [
        ("e1", "k-e1", {"n": "e1"}, 1, "ConnectionError: broker down")
    ]
    assert dead[0].dead_at == NOW + timedelta(minutes=2)
    assert [e.id for e in await store.claim_outbox(NOW + timedelta(minutes=2))] == ["e2"]  # e1 is not claimable
    assert await store.park_exhausted_outbox(NOW + timedelta(minutes=2), 1) == []


async def test_replaying_a_dead_entry_makes_it_claimable_with_a_fresh_attempt_count(store):
    await _store_with_entries(store, "e1")
    await store.claim_outbox(NOW, lease=timedelta(minutes=1))
    await store.park_exhausted_outbox(NOW + timedelta(minutes=2), 1)
    assert await store.replay_dead_outbox(["e1", "nope"]) == ["e1"]
    assert await store.dead_outbox() == []
    claimed = await store.claim_outbox(NOW + timedelta(minutes=2))
    assert [(e.id, e.attempts, e.last_error) for e in claimed] == [("e1", 1, None)]


async def test_replaying_a_dead_entry_twice_puts_it_back_once(store):
    await _store_with_entries(store, "e1")
    await store.claim_outbox(NOW, lease=timedelta(minutes=1))
    await store.park_exhausted_outbox(NOW + timedelta(minutes=2), 1)
    first, second = await asyncio.gather(store.replay_dead_outbox(["e1"]), store.replay_dead_outbox(["e1"]))
    assert sorted([first, second]) == [[], ["e1"]]
    assert await store.replay_dead_outbox(["e1"]) == []
    assert [e.id for e in await store.claim_outbox(NOW + timedelta(minutes=2))] == ["e1"]
    assert await store.dead_outbox() == []


async def test_a_done_entry_is_not_dead(store):
    await _store_with_entries(store, "e1")
    await store.claim_outbox(NOW, lease=timedelta(minutes=1))
    await store.mark_outbox_done(["e1"])
    assert await store.park_exhausted_outbox(NOW + timedelta(minutes=2), 1) == []
    assert await store.dead_outbox() == []
