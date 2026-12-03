"""MongoStore specifics beyond the shared contract: transactions, races between separate clients (as between two
app processes), outbox lease contention, atomicity, value fidelity (odd keys, large documents, timezone-aware
dates), operator injection, setup, and secrecy of connection details.

The cases that need a server skip with a reason unless `DOMAIN_STATE_TEST_MONGO_URI` points at a reachable replica
set, and fail instead when `DOMAIN_STATE_REQUIRE_MONGO=1` (tests/mongo_support.py).
"""

from __future__ import annotations

import asyncio
import secrets
import time
from datetime import UTC, datetime, timedelta, timezone
from urllib.parse import urlsplit

import pytest
from pydantic import ValidationError
from pymongo import AsyncMongoClient, IndexModel, ReadPreference
from pymongo.asynchronous.client_session import AsyncClientSession
from pymongo.errors import AutoReconnect, DocumentTooLarge, NetworkTimeout, OperationFailure

from domain_state.errors import OpRecordTakenError, VersionConflictError
from domain_state.frames import ItemCreated
from domain_state.ports import AllowAllAuthorizer, OpRecord, OutboxEntry
from domain_state.service import DomainService
from domain_state.stores import mongo as mongo_module
from domain_state.stores.mongo import (
    AGGREGATES,
    InvalidStoreKeyError,
    MongoAuthorizationError,
    MongoCommitUnknownError,
    MongoConfigurationError,
    MongoConnectionError,
    MongoDocumentTooLargeError,
    MongoIndexConflictError,
    MongoNotSetUpError,
    MongoOperationError,
    MongoSettings,
    MongoSetupTimeoutError,
    MongoStore,
    MongoTransactionsUnsupportedError,
)
from examples import estimate_domain
from tests.conftest import OWNER, FakeClock, ctx
from tests.mongo_support import (
    AUTH_ADMIN_URI,
    AUTH_DATABASE,
    AUTH_URI,
    REQUIRED,
    STANDALONE_URI,
    URI,
    end_open_transactions,
    failpoint,
    fresh_database,
    mongo_store,
    needs_mongo,
    settings_for,
)
from tests.test_store_contract import ACTOR, NOW, _commit, _create_with_record, _entry, _frame, _listed_commit

SECRET = "not-a-real-password"  # pragma: allowlist secret
UNREACHABLE = f"mongodb://svc-user:{SECRET}@127.0.0.1:1/?directConnection=true"
LEAKY = f"svc-user:{SECRET}@127.0.0.1:27017: connection closed"


def assert_no_driver_trace(error: BaseException) -> None:
    """The error holds no other exception, as cause or as context, so no host, port or credential can come out
    of its chain. (`raise ... from None` alone leaves the driver error in `__context__`.)"""
    assert error.__cause__ is None, "has a __cause__"
    assert error.__context__ is None, "has a __context__"


def assert_no_connection_details(error: BaseException) -> None:
    rendered = str(error) + repr(error)
    for needle in (SECRET, "svc-user", "127.0.0.1", "27017"):
        assert needle not in rendered
    assert_no_driver_trace(error)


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
    assert_no_driver_trace(caught.value)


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


# --- hardening from the review of #61 (#62) ---------------------------------------------------------------

MALFORMED_URIS = [
    f"mongodb://svc-user:{SECRET}@/?directConnection=true",
    f"notmongodb://svc-user:{SECRET}@127.0.0.1:1/",
    f"mongodb://svc-user:{SECRET}@127.0.0.1:99999/",
    f"mongodb://svc-user:{SECRET}@127.0.0.1:1/?heartbeatFrequencyMS=1",
]


@pytest.mark.parametrize("uri", MALFORMED_URIS)
async def test_a_malformed_uri_gives_a_named_error_that_does_not_echo_it(uri):
    for method in ("open", "setup"):
        store = MongoStore(MongoSettings(uri=uri, database="d"))
        with pytest.raises(MongoConfigurationError) as caught:
            await getattr(store, method)()
        rendered = str(caught.value) + repr(caught.value)
        assert SECRET not in rendered and "svc-user" not in rendered
        assert_no_driver_trace(caught.value)


def test_the_pool_size_has_a_modest_default_and_is_read_from_the_environment():
    assert MongoSettings(uri=UNREACHABLE, database="d").max_pool_size == 10
    env = {
        "DOMAIN_STATE_MONGO_URI": UNREACHABLE,
        "DOMAIN_STATE_MONGO_DATABASE": "d",
        "DOMAIN_STATE_MONGO_MAX_POOL_SIZE": "4",
    }
    assert MongoSettings.from_env(env).max_pool_size == 4
    with pytest.raises(ValidationError):
        MongoSettings(uri=UNREACHABLE, database="d", max_pool_size=0)


@needs_mongo
@pytest.mark.mongo
async def test_the_pool_is_bounded_by_the_setting_and_not_by_the_driver_default_or_the_uri():
    for kwargs, wanted in (({}, 10), ({"max_pool_size": 3}, 3), ({"uri_suffix": "&maxPoolSize=50"}, 10)):
        async with mongo_store(**kwargs) as store:
            assert (await store.open()).options.pool_options.max_pool_size == wanted


@needs_mongo
@pytest.mark.mongo
async def test_commits_use_majority_writes_and_primary_reads_whatever_the_uri_says(monkeypatch):
    seen = {}
    original = AsyncClientSession.with_transaction

    async def spy(self, callback, read_concern=None, write_concern=None, read_preference=None, max_commit_time_ms=None):
        seen["write_concern"], seen["read_preference"] = write_concern, read_preference
        return await original(self, callback, read_concern, write_concern, read_preference, max_commit_time_ms)

    monkeypatch.setattr(AsyncClientSession, "with_transaction", spy)
    async with mongo_store(uri_suffix="&w=1&readPreference=secondaryPreferred") as store:
        client = await store.open()
        assert client.write_concern.document == {"w": "majority"}
        assert client.read_preference.mode == ReadPreference.PRIMARY.mode
        await store.commit(_commit(None, 1))
        assert seen["write_concern"].document == {"w": "majority"}
        assert seen["read_preference"].mode == ReadPreference.PRIMARY.mode


CALLS = {
    "load": lambda s: s.load("a1"),
    "history": lambda s: s.history("a1"),
    "get_op_record": lambda s: s.get_op_record("a1", "k", NOW),
    "read_frames": lambda s: s.read_frames("a1", 0),
    "claim_outbox": lambda s: s.claim_outbox(NOW),
    "mark_outbox_done": lambda s: s.mark_outbox_done(["e1"]),
    "compact": lambda s: s.compact("a1", 1),
    "purge_expired_op_records": lambda s: s.purge_expired_op_records(NOW),
    "commit": lambda s: s.commit(_commit(1, 2, op_id="x")),
}


SLACK = 2.5
"""Seconds a call may take beyond `timeout_ms`: one round trip to a local server, pymongo's retry backoff
(at most 0.5 s) and the scheduler."""


@needs_mongo
@pytest.mark.mongo
@pytest.mark.parametrize("name", CALLS)
async def test_a_connection_that_drops_after_open_is_a_named_error_within_the_deadline(name):
    async with mongo_store(timeout_ms=3000) as store:
        await store.commit(_commit(None, 1))
        async with failpoint(["find", "insert", "update", "delete"], closeConnection=True):
            started = time.monotonic()
            with pytest.raises(MongoConnectionError) as caught:
                await CALLS[name](store)
            assert time.monotonic() - started < 3 + SLACK
        assert_no_connection_details(caught.value)
        assert (await store.load("a1")).version == 1  # the store recovers once the server answers again


@needs_mongo
@pytest.mark.mongo
@pytest.mark.parametrize("name", ["commit", "read_frames", "claim_outbox"])
async def test_a_transaction_that_keeps_failing_transiently_stops_at_the_deadline_not_after_120_seconds(name):
    """The driver re-runs a transaction for as long as the server labels the failure transient, for 120 s unless
    the caller's deadline ends it first (one commit took 69 s in CI with a 2.5 s `timeout_ms`)."""
    async with mongo_store(timeout_ms=2500) as store:
        await store.commit(_commit(None, 1))
        failure = {"errorCode": 112, "errorLabels": ["TransientTransactionError"]}
        async with failpoint(["find", "insert", "update"], **failure):
            started = time.monotonic()
            with pytest.raises(MongoConnectionError) as caught:
                await CALLS[name](store)
            assert time.monotonic() - started < 2.5 + SLACK
        assert_no_connection_details(caught.value)
        assert (await store.load("a1")).version == 1


@needs_mongo
@pytest.mark.mongo
async def test_a_commit_whose_result_is_unknown_says_so_within_the_deadline_and_leaves_all_or_nothing():
    async with mongo_store(timeout_ms=2500) as store:
        async with failpoint(["commitTransaction"], closeConnection=True):
            started = time.monotonic()
            with pytest.raises(MongoCommitUnknownError) as caught:
                await store.commit(_commit(None, 1, op_id="k"))
            assert time.monotonic() - started < 2.5 + SLACK
        assert_no_connection_details(caught.value)
        await end_open_transactions()
        landed = await store.load("a1")
        frames = await store.history("a1")
        record = await store.get_op_record("a1", "k", NOW)
        assert (landed is None, frames == [], record is None) in {(True, True, True), (False, False, False)}


@needs_mongo
@pytest.mark.mongo
async def test_a_commit_that_outlasts_the_deadline_is_unknown_never_a_failure():
    """The server holds `commitTransaction` longer than the deadline. The caller is told the outcome is unknown
    (not a connection failure it could retry as a new write), the state is all or nothing, and the same `op_id`
    is the safe way to find out."""
    async with mongo_store(timeout_ms=1500) as store:
        async with failpoint(["commitTransaction"], mode={"times": 1}, blockConnection=True, blockTimeMS=4000):
            started = time.monotonic()
            with pytest.raises(MongoCommitUnknownError) as caught:
                await store.commit(_commit(None, 1, op_id="k"))
            assert time.monotonic() - started < 1.5 + SLACK
        assert_no_connection_details(caught.value)
        await asyncio.sleep(3)
        await end_open_transactions()
        landed = await store.load("a1")
        frames = await store.history("a1")
        record = await store.get_op_record("a1", "k", NOW)
        assert (landed is None, frames == [], record is None) in {(True, True, True), (False, False, False)}
        if landed is not None:
            with pytest.raises(OpRecordTakenError):  # it landed: replaying the same op_id is refused
                await store.commit(_commit(None, 1, op_id="k"))
        else:
            await store.commit(_commit(None, 1, op_id="k"))  # it did not: the replay applies it once
            assert [f.version for f in await store.history("a1")] == [1]


@needs_mongo
@pytest.mark.mongo
async def test_a_commit_that_fails_its_write_concern_is_unknown_not_a_failure():
    wc_error = {"code": 64, "errmsg": "waiting for replication timed out"}
    async with mongo_store(timeout_ms=2500) as store:
        async with failpoint(["commitTransaction"], writeConcernError=wc_error):
            started = time.monotonic()
            with pytest.raises(MongoCommitUnknownError):
                await store.commit(_commit(None, 1, op_id="k"))
            assert time.monotonic() - started < 2.5 + SLACK
        await end_open_transactions()


# --- the driver error never rides along (no server needed) -------------------------------------------------


DRIVER_ERRORS = {
    "connection": (AutoReconnect(LEAKY), MongoConnectionError),
    "timeout": (NetworkTimeout(LEAKY), MongoConnectionError),
    "refused": (OperationFailure(LEAKY, code=2), MongoOperationError),
    "denied": (OperationFailure(LEAKY, code=13), MongoAuthorizationError),
    "unknown commit": (
        OperationFailure(LEAKY, code=64, details={"errorLabels": ["UnknownTransactionCommitResult"]}),
        MongoCommitUnknownError,
    ),
}


@pytest.mark.parametrize("kind", DRIVER_ERRORS)
@pytest.mark.parametrize("name", CALLS)
async def test_a_driver_error_from_any_call_leaves_no_trace_of_itself_on_the_named_error(name, kind, monkeypatch):
    driver_error, named = DRIVER_ERRORS[kind]

    async def fail(self):
        raise driver_error

    monkeypatch.setattr(MongoStore, "open", fail)
    store = MongoStore(MongoSettings(uri=UNREACHABLE, database="d"))
    with pytest.raises(named) as caught:
        await CALLS[name](store)
    assert_no_connection_details(caught.value)


@pytest.mark.parametrize("method", ["open", "setup"])
async def test_startup_errors_leave_no_trace_of_the_driver_error(method):
    store = MongoStore(MongoSettings(uri=UNREACHABLE, database="d", timeout_ms=700))
    with pytest.raises(MongoConnectionError) as caught:
        await getattr(store, method)()
    assert_no_connection_details(caught.value)


async def test_a_too_large_document_error_leaves_no_trace(monkeypatch):
    async def too_large(self, body):
        raise DocumentTooLarge(LEAKY)

    monkeypatch.setattr(MongoStore, "_transaction", too_large)
    store = MongoStore(MongoSettings(uri=UNREACHABLE, database="d"))
    with pytest.raises(MongoDocumentTooLargeError) as caught:
        await store.commit(_commit(None, 1))
    assert_no_connection_details(caught.value)


# --- setup on a large collection (no server needed) ---------------------------------------------------------


async def test_setup_that_runs_out_of_time_building_an_index_says_so_and_is_not_a_connection_error(monkeypatch):
    """Building `outbox_order` on a very large outbox can take longer than `timeout_ms`; the build goes on in the
    server, so the answer is not "the connection failed"."""

    async def hello(client):
        return {"setName": "rs0", "maxWireVersion": 25}

    async def slow_build(db):
        raise NetworkTimeout(LEAKY)

    monkeypatch.setattr(MongoStore, "_hello", staticmethod(hello))
    monkeypatch.setattr(mongo_module, "ensure_indexes", slow_build)
    store = MongoStore(MongoSettings(uri=UNREACHABLE, database="d"))
    with pytest.raises(MongoSetupTimeoutError) as caught:
        await store.setup()
    assert not isinstance(caught.value, MongoConnectionError)
    assert "timeout_ms" in str(caught.value)
    assert_no_connection_details(caught.value)


@needs_mongo
@pytest.mark.mongo
async def test_a_refusal_by_the_server_after_open_is_a_named_error_with_its_code_only():
    async with mongo_store() as store:
        async with failpoint(["find"], errorCode=13):
            with pytest.raises(MongoAuthorizationError):
                await store.load("a1")
        async with failpoint(["find"], errorCode=2):
            with pytest.raises(MongoOperationError, match="code 2") as caught:
                await store.load("a1")
        assert "127.0.0.1" not in str(caught.value)


@needs_mongo
@pytest.mark.mongo
async def test_a_commit_that_lands_but_is_acknowledged_late_is_applied_once():
    wc_error = {"code": 64, "errmsg": "waiting for replication timed out"}
    async with mongo_store(timeout_ms=10_000) as store:
        async with failpoint(["commitTransaction"], mode={"times": 1}, writeConcernError=wc_error):
            await store.commit(_commit(None, 1, op_id="k"))
        assert (await store.load("a1")).version == 1
        assert [f.version for f in await store.history("a1")] == [1]
        assert (await store.get_op_record("a1", "k", NOW)).op_id == "k"


class _Pausing(MongoStore):
    """Writes everything of a commit, then waits forever inside the transaction, as a stalled commit would."""

    reached: asyncio.Event

    async def _commit(self, session, c):
        await super()._commit(session, c)
        self.reached.set()
        await asyncio.Event().wait()


async def _open_transactions() -> int:
    client = AsyncMongoClient(URI, serverSelectionTimeoutMS=10000)
    try:
        status = await client.admin.command("serverStatus")
        return status["transactions"]["currentOpen"]
    finally:
        await client.close()


@needs_mongo
@pytest.mark.mongo
async def test_cancelling_a_commit_mid_transaction_aborts_it_and_frees_the_aggregate():
    database = fresh_database()
    async with mongo_store(database) as seed, mongo_store(database, store_class=_Pausing) as stalled:
        await seed.commit(_commit(None, 1))
        open_before = await _open_transactions()
        stalled.reached = asyncio.Event()
        task = asyncio.create_task(stalled.commit(_commit(1, 2, op_id="c")))
        await asyncio.wait_for(stalled.reached.wait(), 20)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        # Nothing of the cancelled commit is visible, and no open transaction still holds the aggregate: the same
        # write goes through at once (a leaked transaction would make it conflict until the deadline).
        assert await _open_transactions() == open_before  # the server holds no transaction of the cancelled commit
        assert (await seed.load("a1")).version == 1
        assert await seed.get_op_record("a1", "c", NOW) is None
        started = time.monotonic()
        await seed.commit(_commit(1, 2, op_id="c"))
        assert time.monotonic() - started < 5
        assert (await seed.load("a1")).version == 2
        assert [f.version for f in await seed.history("a1")] == [1, 2]


def _stages(node):
    yield node.get("stage")
    for child in [node["inputStage"]] if "inputStage" in node else node.get("inputStages", []):
        yield from _stages(child)


@needs_mongo
@pytest.mark.mongo
async def test_the_outbox_index_is_in_the_claim_order_so_the_oldest_entries_need_no_sort():
    async with mongo_store() as store:
        db = (await store.open())[store._settings.database]
        explained = await db.command(
            "explain",
            {"find": "outbox", "filter": {}, "sort": {"created_at": 1, "_id": 1}, "hint": "outbox_order", "limit": 5},
            verbosity="queryPlanner",
        )
        stages = list(_stages(explained["queryPlanner"]["winningPlan"]))
        assert "IXSCAN" in stages and "SORT" not in stages


@needs_mongo
@pytest.mark.mongo
async def test_a_claim_scans_a_bounded_window_and_finds_the_rest_once_leases_lapse(monkeypatch):
    monkeypatch.setattr(mongo_module, "_CLAIM_SCAN_MIN", 3, raising=False)
    monkeypatch.setattr(mongo_module, "_CLAIM_SCAN_FACTOR", 1, raising=False)
    async with mongo_store() as store:
        commit = _commit(None, 1)
        commit.outbox = [_entry(f"e{i}", i) for i in range(6)]
        await store.commit(commit)
        assert [e.id for e in await store.claim_outbox(NOW, limit=3)] == ["e0", "e1", "e2"]
        # The three oldest are leased, so the window of 3 holds nothing ready: the claim ends rather than reading
        # on through a long run of leased entries.
        assert await store.claim_outbox(NOW, limit=3) == []
        later = NOW + timedelta(minutes=6)
        assert [e.id for e in await store.claim_outbox(later, limit=3)] == ["e0", "e1", "e2"]


_FIRST_RELEASE_INDEXES = {
    "aggregates": [],
    "frames": [
        ([("aggregate_id", 1), ("version", 1), ("seq", 1)], True, "frames_position"),
        ([("aggregate_id", 1), ("item_id", 1)], False, "frames_by_item"),
    ],
    "op_records": [
        ([("key", 1), ("op_id", 1)], True, "op_records_key"),
        ([("expires_at", 1)], False, "op_records_expiry"),
    ],
    "outbox": [([("claimed_until", 1), ("created_at", 1)], False, "outbox_ready")],
}


async def _first_release_database(database: str) -> None:
    """The collections and indexes exactly as the first release's `setup()` made them."""
    client = AsyncMongoClient(URI, serverSelectionTimeoutMS=10000)
    try:
        for name, indexes in _FIRST_RELEASE_INDEXES.items():
            await client[database].create_collection(name)
            if indexes:
                await client[database][name].create_indexes(
                    [IndexModel(keys, unique=unique, name=index) for keys, unique, index in indexes]
                )
    finally:
        await client.close()


@needs_mongo
@pytest.mark.mongo
async def test_a_database_set_up_by_the_first_release_is_refused_until_setup_adds_the_new_index():
    async with mongo_store(setup=False) as store:
        await _first_release_database(store._settings.database)
        with pytest.raises(MongoNotSetUpError, match="outbox_order"):
            await store.open()
        await store.setup()
        await store.open()
        await store.commit(_commit(None, 1))
        assert (await store.load("a1")).version == 1


@needs_mongo
@pytest.mark.mongo
@pytest.mark.parametrize(
    ("collection", "name", "keys", "unique"),
    [
        ("op_records", "op_records_key", [("key", 1), ("op_id", 1)], False),
        ("op_records", "op_records_key", [("op_id", 1), ("key", 1)], True),
        ("frames", "frames_position", [("aggregate_id", 1), ("seq", 1), ("version", 1)], True),
        ("frames", "frames_position", [("aggregate_id", 1), ("version", 1), ("seq", 1)], False),
    ],
    ids=["op-not-unique", "op-other-keys", "frames-other-keys", "frames-not-unique"],
)
async def test_open_checks_that_indexes_are_unique_and_keyed_as_required_and_setup_names_the_conflict(
    collection, name, keys, unique
):
    async with mongo_store() as store:
        col = (await store.open())[store._settings.database][collection]
        await col.drop_index(name)
        await col.create_index(keys, unique=unique, name=name)
        fresh = MongoStore(settings_for(store._settings.database))
        try:
            with pytest.raises(MongoNotSetUpError, match=name):
                await fresh.open()
            with pytest.raises(MongoIndexConflictError, match=name):
                await fresh.setup()
        finally:
            await fresh.close()


class _FirstAggregateReadMisses(MongoStore):
    """The first read of an aggregate in a commit answers "absent" (a stale read), as if the aggregate had been
    created between the read and the insert."""

    misses = 1

    async def _col(self, name):
        col = await super()._col(name)
        if name != AGGREGATES or not self.misses:
            return col
        store = self

        class Stale:
            def __getattr__(self, attribute):
                return getattr(col, attribute)

            async def find_one(self, *args, **kwargs):
                if store.misses:
                    store.misses -= 1
                    return None
                return await col.find_one(*args, **kwargs)

        return Stale()


@needs_mongo
@pytest.mark.mongo
async def test_a_creation_race_that_ends_in_a_duplicate_key_reports_the_real_version():
    database = fresh_database()
    async with mongo_store(database) as seed, mongo_store(database, store_class=_FirstAggregateReadMisses) as racer:
        await seed.commit(_commit(None, 1))
        await seed.commit(_commit(1, 2))
        with pytest.raises(VersionConflictError) as caught:
            await racer.commit(_commit(None, 1))
        assert caught.value.current_version == 2
        assert (await seed.load("a1")).version == 2


def _need_auth() -> None:
    assert AUTH_URI and AUTH_ADMIN_URI and AUTH_DATABASE, (
        "DOMAIN_STATE_REQUIRE_MONGO=1 needs DOMAIN_STATE_TEST_MONGO_AUTH_URI, _AUTH_ADMIN_URI and _AUTH_DATABASE"
    )


needs_auth_server = pytest.mark.skipif(not AUTH_URI and not REQUIRED, reason="DOMAIN_STATE_TEST_MONGO_AUTH_URI not set")


@pytest.mark.mongo
@needs_auth_server
async def test_a_login_with_readwrite_on_one_database_works_there_and_is_refused_on_another():
    _need_auth()
    other_name = fresh_database()
    own = MongoStore(MongoSettings(uri=AUTH_URI, database=AUTH_DATABASE, timeout_ms=15_000))
    other = MongoStore(MongoSettings(uri=AUTH_URI, database=other_name, timeout_ms=15_000))
    admin = AsyncMongoClient(AUTH_ADMIN_URI, serverSelectionTimeoutMS=10_000)
    login = AsyncMongoClient(AUTH_URI, serverSelectionTimeoutMS=10_000)
    try:
        await admin.drop_database(AUTH_DATABASE)
        # The premise: the server itself refuses this login on the other database.
        with pytest.raises(OperationFailure) as refused:
            await login[other_name]["probe"].insert_one({"x": 1})
        assert refused.value.code == 13

        await own.setup()
        await own.commit(_commit(None, 1, op_id="k"))
        assert (await own.load("a1")).version == 1
        assert (await own.get_op_record("a1", "k", NOW)).op_id == "k"
        assert [f.version for f in await own.history("a1")] == [1]

        for call in (other.open(), other.setup(), other.load("a1")):
            with pytest.raises(MongoAuthorizationError) as caught:
                await call
            assert SECRET not in str(caught.value) and "ci_app" not in str(caught.value) + repr(caught.value)
        assert other_name not in await admin.list_database_names()
    finally:
        await own.close()
        await other.close()
        await login.close()
        await admin.drop_database(AUTH_DATABASE)
        await admin.close()


@pytest.mark.mongo
@needs_auth_server
async def test_wrong_credentials_are_a_named_error_that_does_not_echo_either_password():
    _need_auth()
    parts = urlsplit(AUTH_URI)
    wrong = secrets.token_hex(8)
    bad = AUTH_URI.replace(f":{parts.password}@", f":{wrong}@")
    assert bad != AUTH_URI
    store = MongoStore(MongoSettings(uri=bad, database=AUTH_DATABASE, timeout_ms=15_000))
    try:
        with pytest.raises(MongoAuthorizationError) as caught:
            await store.open()
    finally:
        await store.close()
    rendered = str(caught.value) + repr(caught.value)
    assert wrong not in rendered and parts.password not in rendered and "ci_app" not in rendered


@needs_mongo
@pytest.mark.mongo
async def test_a_database_without_the_listing_index_still_opens_and_names_the_setup_step_for_listing():
    async with mongo_store() as store:
        await store.commit(_listed_commit("a", "u1", 1))
        db = (await store.open())[store._settings.database]
        await db["aggregates"].drop_index("aggregates_by_owner")
        store._listing_ready = False
        await store.open()
        assert (await store.load("a")).version == 1  # everything but listing works on the old shape
        with pytest.raises(MongoNotSetUpError, match="setup"):
            await store.list_owned("u1", ["thing"], limit=10)
        with pytest.raises(MongoNotSetUpError, match="setup"):
            await store.backfill_listing()
        await store.setup()
        assert [r.id for r in await store.list_owned("u1", ["thing"], limit=10)] == ["a"]


@needs_mongo
@pytest.mark.mongo
async def test_listing_refuses_a_filter_that_is_not_a_plain_string():
    async with mongo_store() as store:
        with pytest.raises(InvalidStoreKeyError):
            await store.list_owned({"$ne": None}, ["thing"], limit=10)  # type: ignore[arg-type]
        with pytest.raises(InvalidStoreKeyError):
            await store.list_owned("u1", [{"$ne": None}], limit=10)  # type: ignore[list-item]


@needs_mongo
@pytest.mark.mongo
async def test_a_later_commit_leaves_the_aggregate_document_with_exactly_the_same_fields():
    """`$set` must not leave a field behind or drop one: the document keeps owner and created_at and gains nothing."""
    async with mongo_store() as store:
        await store.commit(_listed_commit("a", "u1", 1))
        col = (await store.open())[store._settings.database]["aggregates"]
        before = await col.find_one({"_id": "a"})
        await store.commit(_listed_commit("a", None, 9, expected=1, version=2))
        after = await col.find_one({"_id": "a"})
        assert set(after) == set(before)
        assert (after["owner_id"], after["created_at"]) == ("u1", before["created_at"])
        assert after["updated_at"] != before["updated_at"] and after["version"] == 2
        await store.commit(_listed_commit("a", None, 10, expected=2, version=3).model_copy(update={"at": None}))
        assert (await col.find_one({"_id": "a"}))["updated_at"] == after["updated_at"]
