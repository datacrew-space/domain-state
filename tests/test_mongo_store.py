"""MongoStore specifics beyond the shared contract: transactions, races between separate clients (as between two
app processes), outbox lease contention, atomicity, value fidelity (odd keys, large documents, timezone-aware
dates), operator injection, setup, and secrecy of connection details.

The cases that need a server skip with a reason unless `DOMAIN_STATE_TEST_MONGO_URI` points at a reachable replica
set, and fail instead when `DOMAIN_STATE_REQUIRE_MONGO=1` (tests/mongo_support.py).
"""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from domain_state.errors import OpRecordTakenError, VersionConflictError
from domain_state.frames import ItemCreated
from domain_state.ports import AllowAllAuthorizer, OpRecord, OutboxEntry
from domain_state.service import DomainService
from domain_state.stores.mongo import (
    InvalidStoreKeyError,
    MongoConnectionError,
    MongoDocumentTooLargeError,
    MongoNotSetUpError,
    MongoSettings,
    MongoStore,
    MongoTransactionsUnsupportedError,
)
from examples import estimate_domain
from tests.conftest import OWNER, FakeClock, ctx
from tests.mongo_support import (
    REQUIRED,
    STANDALONE_URI,
    URI,
    fresh_database,
    mongo_store,
    needs_mongo,
)
from tests.test_store_contract import ACTOR, NOW, _commit, _create_with_record, _entry, _frame

SECRET = "not-a-real-password"  # pragma: allowlist secret
UNREACHABLE = f"mongodb://svc-user:{SECRET}@127.0.0.1:1/?directConnection=true"


# --- no server needed ------------------------------------------------------------------------------------


def test_settings_never_show_the_uri_in_repr_str_or_dump():
    settings = MongoSettings(uri=UNREACHABLE, database="d")
    for rendered in (repr(settings), str(settings), repr(settings.model_dump()), repr(MongoStore(settings))):
        assert SECRET not in rendered and "svc-user" not in rendered and "127.0.0.1" not in rendered


def test_settings_from_env_names_the_missing_variable_not_a_value():
    with pytest.raises(KeyError, match="DOMAIN_STATE_MONGO_DATABASE"):
        MongoSettings.from_env({"DOMAIN_STATE_MONGO_URI": UNREACHABLE})
    ok = MongoSettings.from_env(
        {
            "DOMAIN_STATE_MONGO_URI": UNREACHABLE,
            "DOMAIN_STATE_MONGO_DATABASE": "d",
            "DOMAIN_STATE_MONGO_TIMEOUT_MS": "750",
        }
    )
    assert (ok.database, ok.timeout_ms) == ("d", 750)


def test_a_zero_deadline_is_refused():
    with pytest.raises(ValidationError):
        MongoSettings(uri=UNREACHABLE, database="d", timeout_ms=0)


async def test_an_unreachable_server_gives_a_named_error_within_the_deadline_without_connection_details(caplog):
    store = MongoStore(MongoSettings(uri=UNREACHABLE, database="d", timeout_ms=700))
    started = time.monotonic()
    with caplog.at_level(0), pytest.raises(MongoConnectionError) as caught:
        await store.load("a1")
    assert time.monotonic() - started < 10
    in_error = str(caught.value) + repr(caught.value)
    assert SECRET not in in_error and "svc-user" not in in_error and "127.0.0.1" not in in_error
    # The driver's own DEBUG loggers (pymongo.*, on only because this test turned them on) name host and port,
    # never the credentials; this module logs nothing.
    assert SECRET not in caplog.text and "svc-user" not in caplog.text
    assert not [r for r in caplog.records if r.name.startswith("domain_state")]
    assert caught.value.__cause__ is None and caught.value.__suppress_context__


async def test_identifiers_that_are_not_strings_are_refused_before_any_query():
    store = MongoStore(MongoSettings(uri=UNREACHABLE, database="d", timeout_ms=700))
    for call in (
        store.load({"$ne": None}),
        store.history({"$gt": ""}),
        store.history("a1", {"$ne": None}),
        store.get_op_record({"$ne": None}, "op", NOW),
        store.get_op_record("k", {"$ne": None}, NOW),
        store.read_frames({"$ne": None}, 0),
        store.mark_outbox_done([{"$ne": None}]),
        store.compact({"$ne": None}, 1),
    ):
        with pytest.raises(InvalidStoreKeyError):
            await call  # raised before the (unreachable) server is touched


# --- fidelity --------------------------------------------------------------------------------------------

ODD_KEYS = {
    "a.b": 1,
    "$set": {"$inc": 2, "x.y.z": [{"$where": "1"}]},
    "$": "dollar",
    "ключ": "значение",
    "emoji 😀": {"日本語": "ok"},
    "": "empty key",
    "lone": "\ud800 surrogate",
}


@needs_mongo
@pytest.mark.mongo
async def test_dots_dollars_and_unicode_in_keys_round_trip_exactly_everywhere():
    async with mongo_store() as store:
        frame = ItemCreated(
            aggregate_id="a1",
            version=1,
            seq=0,
            op_id="op1",
            actor=ACTOR,
            ai_assisted=False,
            collection="things",
            item_id="i1",
            after={
                k: v for k, v in ODD_KEYS.items() if k != "lone"
            },  # frames go through pydantic JSON, which refuses lone surrogates
            at=NOW,
        )
        commit = _commit(None, 1, op_id="k", frames=[frame])
        commit.state = dict(ODD_KEYS)
        commit.op_record.result = dict(ODD_KEYS)
        commit.outbox = [_entry("e1")]
        commit.outbox[0].payload = dict(ODD_KEYS)
        await store.commit(commit)
        assert (await store.load("a1")).state == ODD_KEYS
        assert (await store.get_op_record("a1", "k", NOW)).result == ODD_KEYS
        assert (await store.history("a1"))[0].after == {k: v for k, v in ODD_KEYS.items() if k != "lone"}
        assert (await store.claim_outbox(NOW))[0].payload == ODD_KEYS


@needs_mongo
@pytest.mark.mongo
async def test_a_large_document_round_trips_exactly():
    async with mongo_store() as store:
        commit = _commit(None, 1)
        commit.state = {"ascii": "x" * 6_000_000, "wide": "é" * 3_000_000, "nested": {"n": list(range(1000))}}
        await store.commit(commit)
        assert (await store.load("a1")).state == commit.state


@needs_mongo
@pytest.mark.mongo
async def test_a_too_large_document_gives_a_named_error_and_nothing_is_half_written():
    async with mongo_store() as store:
        await store.commit(_commit(None, 1))
        too_big = _commit(1, 2, op_id="big", frames=[_frame(2)])
        too_big.state = {"blob": "x" * 17_000_000}
        too_big.outbox = [_entry("orphan")]
        with pytest.raises(MongoDocumentTooLargeError):
            await store.commit(too_big)
        assert (await store.load("a1")).state == {"n": 1}
        assert await store.get_op_record("a1", "big", NOW) is None
        assert [f.version for f in await store.history("a1")] == [1]
        assert await store.claim_outbox(NOW) == []

        huge_create = _create_with_record("a9", "huge")
        huge_create.outbox = [_entry("orphan2")]
        huge_create.outbox[0].payload = {"blob": "y" * 17_000_000}
        with pytest.raises(MongoDocumentTooLargeError):
            await store.commit(huge_create)
        assert await store.load("a9") is None
        assert await store.get_op_record("create:thing:s:u1", "huge", NOW) is None


@needs_mongo
@pytest.mark.mongo
async def test_timezone_aware_datetimes_round_trip_with_microseconds():
    tokyo = timezone(timedelta(hours=9))
    created = datetime(2026, 9, 26, 21, 15, 30, 123456, tzinfo=tokyo)
    expires = datetime(2031, 1, 2, 3, 4, 5, 654321, tzinfo=UTC)
    async with mongo_store() as store:
        commit = _commit(None, 1)
        commit.op_record = OpRecord(
            key="a1", op_id="k", fingerprint="f", result={}, created_at=created, expires_at=expires
        )
        commit.outbox = [
            OutboxEntry(
                id="e1",
                topic="frames",
                key="k",
                aggregate_id="a1",
                version=1,
                payload={},
                created_at=created,
                claimed_until=expires,
            )
        ]
        await store.commit(commit)
        record = await store.get_op_record("a1", "k", NOW)
        assert (record.created_at, record.expires_at) == (created, expires)
        assert record.created_at.microsecond == 123456 and record.created_at.utcoffset() is not None
        claimed = await store.claim_outbox(expires + timedelta(seconds=1))
        assert claimed[0].created_at == created and claimed[0].created_at.utcoffset() is not None


@needs_mongo
@pytest.mark.mongo
async def test_ids_that_look_like_operators_are_just_ids():
    async with mongo_store() as store:
        commit = _commit(None, 1)
        commit.aggregate_id = "$ne"
        commit.frames = []
        await store.commit(commit)
        assert (await store.load("$ne")).version == 1
        assert await store.load("a1") is None
        assert await store.load('{"$ne": null}') is None


# --- setup and the server --------------------------------------------------------------------------------


@needs_mongo
@pytest.mark.mongo
async def test_setup_is_repeatable_and_backs_idempotency_and_versions_with_unique_indexes():
    from pymongo import AsyncMongoClient

    async with mongo_store() as store:
        await store.setup()
        await store.setup()
        await store.open()
        client = AsyncMongoClient(URI)
        try:
            db = client[store._settings.database]
            frames = {i["name"]: i async for i in await db["frames"].list_indexes()}
            records = {i["name"]: i async for i in await db["op_records"].list_indexes()}
        finally:
            await client.close()
        assert frames["frames_position"]["unique"] and list(frames["frames_position"]["key"]) == [
            "aggregate_id",
            "version",
            "seq",
        ]
        assert records["op_records_key"]["unique"] and list(records["op_records_key"]["key"]) == ["key", "op_id"]


@needs_mongo
@pytest.mark.mongo
async def test_a_database_that_was_never_set_up_is_refused_with_a_named_error():
    async with mongo_store(setup=False) as store:
        with pytest.raises(MongoNotSetUpError, match="setup"):
            await store.load("a1")


@pytest.mark.mongo
@pytest.mark.skipif(not STANDALONE_URI and not REQUIRED, reason="DOMAIN_STATE_TEST_MONGO_STANDALONE_URI not set")
async def test_a_server_without_transactions_is_refused_at_startup_with_a_named_error():
    assert STANDALONE_URI, "DOMAIN_STATE_REQUIRE_MONGO=1 needs DOMAIN_STATE_TEST_MONGO_STANDALONE_URI"
    store = MongoStore(MongoSettings(uri=STANDALONE_URI, database=fresh_database()))
    try:
        with pytest.raises(MongoTransactionsUnsupportedError, match="replica set"):
            await store.open()
        with pytest.raises(MongoTransactionsUnsupportedError):
            await store.load("a1")  # nothing quietly works without the transaction
    finally:
        await store.close()


# --- durability, races, atomicity ------------------------------------------------------------------------


@needs_mongo
@pytest.mark.mongo
async def test_state_frames_and_op_records_survive_reopening():
    database = fresh_database()
    async with mongo_store(database) as first:
        await first.commit(_commit(None, 1, op_id="k"))
        await first.commit(_commit(1, 2))
        await first.close()
        async with mongo_store(database) as second:  # a second client, set up again (repeatable)
            assert (await second.load("a1")).version == 2
            assert [f.version for f in await second.read_frames("a1", 0)] == [1, 2]
            assert (await second.get_op_record("a1", "k", NOW)).op_id == "k"


@needs_mongo
@pytest.mark.mongo
async def test_racing_commits_from_two_clients_have_exactly_one_winner():
    database = fresh_database()
    async with mongo_store(database) as one, mongo_store(database) as two:
        await one.commit(_commit(None, 1))
        results = await asyncio.gather(
            one.commit(_commit(1, 2, frames=[_frame(2, item_id="x")])),
            two.commit(_commit(1, 2, frames=[_frame(2, item_id="y")])),
            return_exceptions=True,
        )
        assert sorted(type(r).__name__ for r in results) == ["NoneType", "VersionConflictError"]
        assert (await one.load("a1")).version == 2
        assert len(await two.history("a1")) == 2


@needs_mongo
@pytest.mark.mongo
async def test_many_racing_commits_leave_one_winner_and_only_domain_errors():
    database = fresh_database()
    async with mongo_store(database) as one, mongo_store(database) as two:
        await one.commit(_commit(None, 1))
        stores = [one, two] * 4
        results = await asyncio.gather(
            *[s.commit(_commit(1, 2, frames=[_frame(2, item_id=f"x{i}")])) for i, s in enumerate(stores)],
            return_exceptions=True,
        )
        losers = [r for r in results if r is not None]
        assert len(losers) == 7 and all(isinstance(r, VersionConflictError) for r in losers)
        assert len(await one.history("a1")) == 2  # one frame from the winner only


@needs_mongo
@pytest.mark.mongo
async def test_racing_creates_of_one_aggregate_have_exactly_one_winner():
    database = fresh_database()
    async with mongo_store(database) as one, mongo_store(database) as two:
        results = await asyncio.gather(
            one.commit(_commit(None, 1)), two.commit(_commit(None, 1)), return_exceptions=True
        )
        assert sorted(type(r).__name__ for r in results) == ["NoneType", "VersionConflictError"]


@needs_mongo
@pytest.mark.mongo
async def test_racing_creates_with_one_op_id_from_two_clients_land_once():
    database = fresh_database()
    async with mongo_store(database) as one, mongo_store(database) as two:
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


@needs_mongo
@pytest.mark.mongo
async def test_op_record_collision_is_reported_before_the_version_check():
    async with mongo_store() as store:
        await store.commit(_create_with_record("a1", "tool-call-1"))
        with pytest.raises(OpRecordTakenError):
            await store.commit(_create_with_record("a1", "tool-call-1"))  # also a version conflict


@needs_mongo
@pytest.mark.mongo
async def test_two_relays_never_claim_the_same_entry_within_a_lease():
    database = fresh_database()
    async with mongo_store(database) as one, mongo_store(database) as two:
        commit = _commit(None, 1)
        commit.outbox = [_entry(f"e{i:02d}", i) for i in range(40)]
        await one.commit(commit)
        claims = await asyncio.gather(*[s.claim_outbox(NOW, limit=7) for s in (one, two, one, two, one, two, one)])
        ids = [e.id for batch in claims for e in batch]
        assert len(ids) == len(set(ids)) == 40


@needs_mongo
@pytest.mark.mongo
async def test_a_failing_frame_insert_leaves_no_partial_state():
    async with mongo_store() as store:
        await store.commit(_commit(None, 1))
        bad = _commit(1, 2, op_id="partial", frames=[_frame(2, 0), _frame(2, 0)])  # duplicate (version, seq)
        bad.outbox = [_entry("orphan")]
        with pytest.raises(Exception, match="duplicate key"):
            await store.commit(bad)
        assert (await store.load("a1")).version == 1
        assert await store.get_op_record("a1", "partial", NOW) is None
        assert [f.version for f in await store.history("a1")] == [1]
        assert await store.claim_outbox(NOW) == []


@needs_mongo
@pytest.mark.mongo
async def test_purging_expired_op_records_keeps_live_ones():
    async with mongo_store() as store:
        await store.commit(_commit(None, 1, op_id="old"))  # expires NOW + 1h
        await store.commit(_create_with_record("b1", "fresh", made_at=NOW + timedelta(hours=2)))
        assert await store.purge_expired_op_records(NOW + timedelta(hours=2)) == 1
        assert await store.get_op_record("create:thing:s:u1", "fresh", NOW + timedelta(hours=2)) is not None


@needs_mongo
@pytest.mark.mongo
async def test_a_losing_cas_reports_the_current_version():
    async with mongo_store() as store:
        await store.commit(_commit(None, 1))
        await store.commit(_commit(1, 2))
        with pytest.raises(VersionConflictError) as caught:
            await store.commit(_commit(1, 2))
        assert caught.value.current_version == 2


@needs_mongo
@pytest.mark.mongo
async def test_a_zero_limit_claims_nothing():
    async with mongo_store() as store:
        commit = _commit(None, 1)
        commit.outbox = [_entry("e1")]
        await store.commit(commit)
        assert await store.claim_outbox(NOW, limit=0) == []
        assert [e.id for e in await store.claim_outbox(NOW)] == ["e1"]


@needs_mongo
@pytest.mark.mongo
async def test_estimate_example_runs_end_to_end_on_mongo():
    async with mongo_store() as store:
        service = DomainService(estimate_domain.domain, store, AllowAllAuthorizer(), clock=FakeClock())
        aid = (await service.create("estimate", {"title": "Kitchen"}, ctx())).aggregate_id
        await service.create_item(
            "estimate", aid, "line_items", {"title": "Tile", "quantity": 2, "cost": {"material": 10, "labor": 5}}, ctx()
        )
        await service.create_item("estimate", aid, "line_items", {"title": "Grout", "cost": {"material": 4}}, ctx())
        read = await service.get("estimate", aid, OWNER)
        assert read.aggregate["total"] == 34.0
        assert read.version == 3
