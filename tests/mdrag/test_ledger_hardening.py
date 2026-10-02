"""Mirror ledger hardening (#15): each test is a probe from the PR #14 review, kept as a regression.

On SQLite always and on Postgres when a DSN is set. Every test that runs workers concurrently is bounded by
`asyncio.timeout`, so a lost wake-up fails the test instead of hanging it."""

from __future__ import annotations

import asyncio
import time

import pytest

from domain_state.mdrag import InMemoryMirrorLedger, MirrorLeaseLostError, MirrorRecord
from domain_state.mdrag.errors import MdragUnavailableError, MdragWriteDeniedError
from tests.mdrag.durable_support import INGEST, handler_over, lost_response_client, slow_ingest_client
from tests.mdrag.test_mirror import TEXT, citation, entry, handler_for
from tests.postgres_support import needs_postgres, postgres_store

# --- 1. A lost upsert response, then the withdraw arrives first ---------------------------------------------


async def deliver_with_lost_response(fake, opened, upsert) -> None:
    """Inline delivery of `upsert`: mdrag commits the Annotation, the response is lost, the outbox keeps it."""
    with pytest.raises(MdragUnavailableError):
        await handler_over(fake, opened, lost_response_client(fake)).handle(upsert)
    assert len(fake.live_annotations()) == 1


async def test_a_withdraw_that_overtakes_a_lost_upsert_response_still_archives_the_annotation(database, fake):
    doc = fake.add_document(TEXT)
    c = citation(doc)
    await deliver_with_lost_response(fake, await database.open(), entry("upsert", c))

    # v2's withdraw is delivered (inline, on the next commit) before the relay retries v1, by a restarted host
    await handler_over(fake, await database.open()).handle(entry("withdraw", c, version=2))
    # the relay retries v1 at last: stale
    await handler_over(fake, await database.open()).handle(entry("upsert", c, version=1))

    assert fake.live_annotations() == []
    record = await (await database.open()).ledger.get(entry("upsert", c).key)
    assert record.action == "withdraw" and record.version == 2 and record.document_uid is not None


async def test_the_in_memory_ledger_also_archives_after_a_lost_upsert_response(fake):
    doc = fake.add_document(TEXT)
    c = citation(doc)
    ledger = InMemoryMirrorLedger()
    lost = handler_for(fake, ledger=ledger)
    lost._client = lost_response_client(fake)
    with pytest.raises(MdragUnavailableError):
        await lost.handle(entry("upsert", c))

    await handler_for(fake, ledger=ledger).handle(entry("withdraw", c, version=2))

    assert fake.live_annotations() == []


async def test_a_withdraw_whose_lost_upsert_no_longer_verifies_is_dead_lettered_and_replays_once_it_does(
    database, fake
):
    doc = fake.add_document(TEXT)
    c = citation(doc)
    await deliver_with_lost_response(fake, await database.open(), entry("upsert", c))
    fake.edit_source(doc, "Entirely different now.")  # the re-post 422s citation_quote_not_found

    opened = await database.open()
    await handler_over(fake, opened).handle(entry("withdraw", c, version=2))

    # drift hides nothing: the Annotation is still live, so the withdraw is not done
    assert len(fake.live_annotations()) == 1
    [letter] = await opened.dead_letters.letters()
    assert letter.entry == entry("withdraw", c, version=2) and letter.error_type == "MdragUnprocessableError"
    assert await opened.ledger.get(entry("upsert", c).key) is None  # nothing recorded: the intent is kept

    # once it can be archived (here the quotation verifies again; mdrag#1924 makes it unconditional), replay
    fake.edit_source(doc, TEXT)
    assert await opened.dead_letters.replay(handler_over(fake, opened)) == 0  # none left

    assert fake.live_annotations() == []
    record = await opened.ledger.get(entry("upsert", c).key)
    assert record.action == "withdraw" and record.version == 2 and record.document_uid is not None


async def test_a_withdraw_whose_lost_upsert_cites_a_document_gone_from_mdrag_is_done(database, fake):
    doc = fake.add_document(TEXT)
    c = citation(doc)
    await deliver_with_lost_response(fake, await database.open(), entry("upsert", c))
    fake.archive_source(doc)  # the cascade (#668) archives the Annotation
    del fake.rows[next(u for u, r in fake.docs.items() if r["id"] == doc)]  # the re-post 422s cited_document_not_found

    opened = await database.open()
    await handler_over(fake, opened).handle(entry("withdraw", c, version=2))

    assert fake.live_annotations() == [] and len(fake.annotations) == 1
    assert await opened.dead_letters.letters() == []
    assert await opened.ledger.get(entry("upsert", c).key) == MirrorRecord(None, "withdraw", 2)


# --- 1b. A refused upsert is not in flight: its withdraw never re-posts it ----------------------------------


async def test_a_withdraw_after_a_dead_lettered_upsert_is_a_no_op(database, fake):
    doc = fake.add_document(TEXT)
    c = citation(doc)
    # the same key already lives in another Collection, so v1 is refused 409 and dead-lettered
    await handler_for(fake, collection="col-other").handle(entry("upsert", c))
    opened = await database.open()
    await handler_over(fake, opened).handle(entry("upsert", c))
    [refused] = await opened.dead_letters.letters()
    assert refused.error_type == "MdragAnnotationCollectionConflictError"
    posts = len(fake.calls("POST", INGEST))

    await handler_over(fake, opened).handle(entry("withdraw", c, version=2))

    assert len(fake.calls("POST", INGEST)) == posts  # no re-post
    assert [letter.entry for letter in await opened.dead_letters.letters()] == [entry("upsert", c)]
    assert await opened.ledger.get(entry("upsert", c).key) == MirrorRecord(None, "withdraw", 2)
    assert len(fake.live_annotations()) == 1  # the other Collection's Annotation is not ours to touch


async def test_a_withdraw_after_an_upsert_refused_transiently_is_a_no_op_not_a_retry_loop(database, fake):
    doc = fake.add_document(TEXT)
    c = citation(doc)
    opened = await database.open()
    handler = handler_over(fake, opened)
    fake.writable.discard("col-mirror")  # the write grant has not landed yet: a bare 403, retryable
    with pytest.raises(MdragWriteDeniedError):
        await handler.handle(entry("upsert", c))
    posts = len(fake.calls("POST", INGEST))

    await handler.handle(entry("withdraw", c, version=2))  # still no grant: it must not need one
    fake.writable.add("col-mirror")
    await handler.handle(entry("upsert", c))  # the relay retries v1 at last: stale

    assert len(fake.calls("POST", INGEST)) == posts
    assert fake.annotations == {}
    assert await opened.dead_letters.letters() == []
    assert await opened.ledger.get(entry("upsert", c).key) == MirrorRecord(None, "withdraw", 2)


async def test_a_refused_retry_of_an_upsert_whose_first_response_was_lost_keeps_it_in_flight(database, fake):
    doc = fake.add_document(TEXT)
    c = citation(doc)
    opened = await database.open()
    await deliver_with_lost_response(fake, opened, entry("upsert", c))  # committed by mdrag
    handler = handler_over(fake, opened)
    fake.writable.discard("col-mirror")
    with pytest.raises(MdragWriteDeniedError):  # the relay's retry is refused, but the first attempt landed
        await handler.handle(entry("upsert", c))
    fake.writable.add("col-mirror")

    await handler.handle(entry("withdraw", c, version=2))

    assert fake.live_annotations() == []


async def test_the_in_memory_ledger_also_drops_an_upsert_refused_transiently(fake):
    doc = fake.add_document(TEXT)
    c = citation(doc)
    handler = handler_for(fake)
    fake.writable.discard("col-mirror")
    with pytest.raises(MdragWriteDeniedError):
        await handler.handle(entry("upsert", c))

    await handler.handle(entry("withdraw", c, version=2))

    assert await handler.ledger.get(entry("upsert", c).key) == MirrorRecord(None, "withdraw", 2)


# --- 2/3. Leases: renewed while held, fenced on write, released on cancel ----------------------------------


async def warmed_up(database, lease_seconds: float):
    """A ledger whose store is open and whose tables exist, so opening a pool does not stall the timed part."""
    ledger = (await database.open(lease_seconds=lease_seconds)).ledger
    async with ledger.exclusive("warm-up"):
        pass
    return ledger


async def test_a_holder_slower_than_the_lease_keeps_it_by_renewing(database):
    one, two = await warmed_up(database, 0.3), await warmed_up(database, 0.3)
    inside: list[str] = []
    overlap: list[tuple[str, list[str]]] = []
    a_in = asyncio.Event()

    async def worker(ledger, name: str, hold: float) -> None:
        async with ledger.exclusive("k"):
            if inside:
                overlap.append((name, list(inside)))
            inside.append(name)
            if name == "A":
                a_in.set()
            await asyncio.sleep(hold)
            inside.remove(name)

    async def late() -> None:
        await a_in.wait()
        await worker(two, "B", 0.01)

    async with asyncio.timeout(10):
        await asyncio.gather(worker(one, "A", 1.0), late())
    assert overlap == []


async def test_a_holder_whose_lease_expired_cannot_write_and_the_next_holder_can(database):
    one, two = await warmed_up(database, 0.2), await warmed_up(database, 0.2)
    a_in, b_done = asyncio.Event(), asyncio.Event()
    stale: list[BaseException] = []

    async def stalled_holder() -> None:
        async with one.exclusive("k") as held:
            a_in.set()
            time.sleep(0.5)  # noqa: ASYNC251  (the whole process stalls, e.g. a GC pause: no heartbeat runs)
            await b_done.wait()
            try:
                await held.put(MirrorRecord("uid-stale", "upsert", 1))
            except MirrorLeaseLostError as error:
                stale.append(error)

    async def next_holder() -> None:
        await a_in.wait()
        async with two.exclusive("k") as held:
            await held.put(MirrorRecord("uid-fresh", "withdraw", 2))
        b_done.set()

    async with asyncio.timeout(10):
        await asyncio.gather(stalled_holder(), next_holder())

    assert len(stale) == 1
    assert await one.get("k") == MirrorRecord("uid-fresh", "withdraw", 2)


async def test_a_lease_cannot_write_after_its_block_exits(database):
    ledger = (await database.open()).ledger
    async with ledger.exclusive("k") as held:
        await held.put(MirrorRecord("u", "upsert", 1))

    with pytest.raises(MirrorLeaseLostError):
        await held.put(MirrorRecord("u", "withdraw", 2))
    assert await ledger.get("k") == MirrorRecord("u", "upsert", 1)


async def test_cancelling_a_lease_acquisition_already_in_the_database_does_not_leak_the_lease(database):
    opened = await database.open(lease_seconds=30)
    async with opened.ledger.exclusive("warm-up"):  # the extra's tables exist
        pass

    async def enter() -> None:
        async with opened.ledger.exclusive("k"):
            await asyncio.sleep(30)

    async with database.writes_blocked():
        task = asyncio.create_task(enter())
        await asyncio.sleep(0.2)  # its lease insert is now waiting on the database, off the event loop
        task.cancel()
    async with asyncio.timeout(5):
        await asyncio.gather(task, return_exceptions=True)
    await asyncio.sleep(0.5)  # the in-flight insert lands (SQLite's busy handler retries every <=100 ms)

    other = (await database.open(lease_seconds=30)).ledger
    async with asyncio.timeout(5):  # a leaked lease would hold the key for 30 s
        async with other.exclusive("k"):
            pass


# --- 2/4. No held connection: reads are never starved and never borrow ------------------------------------


@needs_postgres
@pytest.mark.postgres
async def test_two_keys_in_flight_do_not_starve_the_stores_pool():
    from domain_state.mdrag import StoreMirrorLedger

    async with postgres_store(min_size=1, max_size=2) as store:
        ledger = StoreMirrorLedger(store)
        release = asyncio.Event()
        both_in = asyncio.Barrier(3)

        async def hold(key: str) -> None:
            async with ledger.exclusive(key):
                await both_in.wait()
                await release.wait()  # a slow mdrag call

        tasks = [asyncio.create_task(hold(f"k{i}")) for i in range(2)]
        try:
            async with asyncio.timeout(5):
                await both_in.wait()
            async with asyncio.timeout(2):
                assert await store.load("any-aggregate") is None  # a domain read during two slow mdrag calls
        finally:
            release.set()
            async with asyncio.timeout(5):
                await asyncio.gather(*tasks)


async def test_reads_while_a_key_is_held_in_the_same_process_do_not_borrow_the_holders_connection(database):
    ledger = (await database.open()).ledger
    async with asyncio.timeout(10):
        async with ledger.exclusive("k") as held:
            await held.put(MirrorRecord("u", "upsert", 1))
            seen = await asyncio.gather(*(ledger.get("k") for _ in range(5)), held.get())
    assert seen == [MirrorRecord("u", "upsert", 1)] * 6


async def test_two_workers_on_a_new_key_take_turns_and_each_sees_no_record_until_one_is_written(database):
    a, b, observer = (await database.open()).ledger, (await database.open()).ledger, (await database.open()).ledger
    inside: list[str] = []
    overlap: list[str] = []
    seen: list[MirrorRecord | None] = []

    async def worker(ledger, name: str) -> None:
        async with ledger.exclusive("new") as held:
            if inside:
                overlap.append(name)
            inside.append(name)
            seen.append(await held.get())
            seen.append(await observer.get("new"))
            await asyncio.sleep(0.1)
            inside.remove(name)

    async with asyncio.timeout(10):
        await asyncio.gather(worker(a, "A"), worker(b, "B"))
    assert overlap == [] and seen == [None] * 4


@needs_postgres
@pytest.mark.postgres
async def test_a_slow_mdrag_call_outlasting_idle_in_transaction_timeout_still_records_its_upsert(fake):
    from domain_state.mdrag import StoreDeadLetters, StoreMirrorLedger
    from tests.mdrag.durable_support import Opened

    async with postgres_store(server_settings={"idle_in_transaction_session_timeout": "200"}) as store:
        opened = Opened(store, StoreMirrorLedger(store), StoreDeadLetters(store))
        doc = fake.add_document(TEXT)
        async with asyncio.timeout(10):
            await handler_over(fake, opened, slow_ingest_client(fake, 0.6)).handle(entry("upsert", citation(doc)))

        assert len(fake.live_annotations()) == 1
        assert (await opened.ledger.get(entry("upsert", citation(doc)).key)).action == "upsert"


async def test_a_block_that_raises_keeps_its_own_error_when_the_release_also_fails(tmp_path):
    from domain_state.mdrag import StoreMirrorLedger
    from domain_state.stores.sqlite import SqliteStore

    store = SqliteStore(str(tmp_path / "ds.db"))
    ledger = StoreMirrorLedger(store)
    with pytest.raises(RuntimeError, match="mdrag call failed") as raised:
        async with ledger.exclusive("k"):
            store.close()  # the database goes away mid-block, so releasing the lease fails too
            raise RuntimeError("mdrag call failed")
    assert any("lease" in note for note in getattr(raised.value, "__notes__", []))


async def test_each_failed_renewal_is_logged_and_the_heartbeat_keeps_trying(tmp_path, caplog):
    import sqlite3

    from domain_state.mdrag import StoreMirrorLedger
    from domain_state.stores.sqlite import SqliteStore

    ledger = StoreMirrorLedger(SqliteStore(str(tmp_path / "ds.db")), lease_seconds=0.3)
    renew = ledger._backend.renew
    failures = 0

    async def blip(*args):
        nonlocal failures
        if failures < 1:
            failures += 1
            raise sqlite3.OperationalError("database is locked")
        return await renew(*args)

    ledger._backend.renew = blip
    with caplog.at_level("WARNING", logger="domain_state.mdrag.durable"):
        async with ledger.exclusive("k") as lease:
            await asyncio.sleep(0.45)  # a failed beat, then renewals that keep the lease past its first expiry
            await lease.put(MirrorRecord(None, "withdraw", 1))

    renewals = [r for r in caplog.records if "renewing the lease" in r.getMessage()]
    assert len(renewals) == 1
    assert all("'k'" in r.getMessage() and "OperationalError" in r.getMessage() for r in renewals)
