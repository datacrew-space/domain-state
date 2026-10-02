"""Store-backed `MirrorLedger` and dead-letter sink (#13), on SQLite always and on Postgres when a DSN is set.

A "restart" is a fresh store, ledger and handler over the same database (the `database` fixture). Every test that
runs workers concurrently is bounded by `asyncio.timeout`."""

from __future__ import annotations

import asyncio

import pytest

from domain_state.mdrag import MirrorRecord, StoreDeadLetters, StoreMirrorLedger, replay_dead_letters
from tests.mdrag.durable_support import client_around, handler_over
from tests.mdrag.test_mirror import TEXT, citation, entry


async def test_a_restart_between_the_upsert_and_a_later_withdraw_still_archives(database, fake):
    doc = fake.add_document(TEXT)
    c = citation(doc)
    await handler_over(fake, await database.open()).handle(entry("upsert", c, version=1))
    assert len(fake.live_annotations()) == 1

    await handler_over(fake, await database.open()).handle(entry("withdraw", c, version=2))  # a restarted host

    assert fake.live_annotations() == []


async def test_a_concurrent_v1_upsert_and_v2_withdraw_end_archived_with_the_ledger_at_v2(database, fake):
    doc = fake.add_document(TEXT)
    c = citation(doc)
    in_mdrag, finish_upsert = asyncio.Event(), asyncio.Event()

    async def hold_the_upsert_in_mdrag(_request) -> None:
        in_mdrag.set()
        await finish_upsert.wait()

    # two delivery workers: separate stores and handlers over one database, as two processes would be
    first = handler_over(fake, await database.open(), client_around(fake, before_ingest=hold_the_upsert_in_mdrag))
    second = handler_over(fake, await database.open())

    async with asyncio.timeout(10):
        upsert = asyncio.create_task(first.handle(entry("upsert", c, version=1)))
        await in_mdrag.wait()  # the upsert holds the key and is mid mdrag call
        withdraw = asyncio.create_task(second.handle(entry("withdraw", c, version=2)))
        done, _ = await asyncio.wait({withdraw}, timeout=0.5)
        assert not done, "the withdraw ran while the upsert held the key"
        finish_upsert.set()
        await asyncio.gather(upsert, withdraw)

    assert fake.live_annotations() == []
    record = await (await database.open()).ledger.get(entry("upsert", c).key)
    assert record.action == "withdraw" and record.version == 2


async def test_an_upsert_replayed_after_its_withdraw_was_delivered_is_dropped_as_stale(database, fake):
    doc = fake.add_document(TEXT)
    c = citation(doc)

    await handler_over(fake, await database.open()).handle(entry("withdraw", c, version=2))
    await handler_over(fake, await database.open()).handle(entry("upsert", c, version=1))  # replayed late

    assert fake.live_annotations() == []
    assert (await (await database.open()).ledger.get(entry("upsert", c).key)).version == 2


async def test_exclusive_holds_other_workers_off_the_same_key_but_not_other_keys(database):
    one, two = (await database.open()).ledger, (await database.open()).ledger
    order: list[str] = []
    inside = asyncio.Event()
    release = asyncio.Event()

    async def holder():
        async with one.exclusive("k"):
            inside.set()
            await release.wait()
            order.append("holder done")

    async def waiter():
        await inside.wait()
        async with two.exclusive("k"):
            order.append("waiter in")

    async def other_key():
        await inside.wait()
        async with two.exclusive("other"):
            order.append("other key in")

    tasks = [asyncio.create_task(t()) for t in (holder, waiter, other_key)]
    try:
        async with asyncio.timeout(10):
            while "other key in" not in order:  # the other key is not held off
                await asyncio.sleep(0.02)
        await asyncio.sleep(0.3)
        assert order == ["other key in"]  # the waiter on the held key is
        release.set()
        async with asyncio.timeout(10):
            await asyncio.gather(*tasks)
        assert order == ["other key in", "holder done", "waiter in"]
    finally:
        release.set()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def test_a_block_that_raises_releases_the_key_and_keeps_no_trace_of_it(database):
    opened = await database.open()
    with pytest.raises(RuntimeError):
        async with opened.ledger.exclusive("k"):
            raise RuntimeError("mdrag call failed")

    async with asyncio.timeout(5), (await database.open()).ledger.exclusive("k"):  # not stuck
        assert await opened.ledger.get("k") is None


async def test_records_round_trip_across_a_restart_including_a_withdrawn_never_mirrored_key(database):
    first = (await database.open()).ledger
    async with first.exclusive("a") as held:
        await held.put(MirrorRecord("uid-1", "upsert", 3))
    async with first.exclusive("b") as held:
        await held.put(MirrorRecord(None, "withdraw", 4))
    async with first.exclusive("a") as held:
        await held.put(MirrorRecord("uid-1", "withdraw", 5))

    again = (await database.open()).ledger
    assert await again.get("a") == MirrorRecord("uid-1", "withdraw", 5)
    assert await again.get("b") == MirrorRecord(None, "withdraw", 4)
    assert await again.get("missing") is None


async def test_an_entry_replayed_after_a_crash_before_the_ack_does_not_call_mdrag_again(database, fake):
    doc = fake.add_document(TEXT)
    c = citation(doc)
    await handler_over(fake, await database.open()).handle(entry("upsert", c, version=1))
    calls = len(fake.requests)

    await handler_over(fake, await database.open()).handle(entry("upsert", c, version=1))  # the relay redelivers

    assert len(fake.live_annotations()) == 1
    assert len(fake.requests) == calls


async def test_dead_letters_survive_a_restart_whole_and_replay_once_the_cause_is_fixed(database, fake):
    doc = fake.add_document(TEXT)
    c = citation(doc)
    broken = handler_over(fake, await database.open(), app_credential=None)  # an owned kind it may not write
    poison = entry("upsert", c)
    await broken.handle(poison)
    assert fake.live_annotations() == []

    restarted = await database.open()
    (letter,) = await restarted.dead_letters.letters()
    assert letter.entry == poison and letter.error_type == "MdragKindNotOwnedError"

    fixed = handler_over(fake, restarted)  # the right kind
    assert await restarted.dead_letters.replay(fixed) == 0

    assert len(fake.live_annotations()) == 1
    assert await (await database.open()).dead_letters.letters() == []


async def test_a_dead_letter_that_fails_again_on_replay_stays_buried_once(database, fake):
    doc = fake.add_document(TEXT)
    broken = handler_over(fake, await database.open(), app_credential=None)  # an owned kind it may not write
    await broken.handle(entry("upsert", citation(doc)))
    opened = await database.open()

    assert await opened.dead_letters.replay(broken) == 1  # still broken

    assert len(await opened.dead_letters.letters()) == 1


async def test_replay_dead_letters_also_takes_the_durable_letters(database, fake):
    doc = fake.add_document(TEXT)
    broken = handler_over(fake, await database.open(), app_credential=None)  # an owned kind it may not write
    await broken.handle(entry("upsert", citation(doc)))
    opened = await database.open()

    await replay_dead_letters(handler_over(fake, opened), await opened.dead_letters.letters())

    assert len(fake.live_annotations()) == 1


def test_a_store_with_no_durable_tables_is_refused_by_name():
    from domain_state.mdrag.errors import UnsupportedLedgerStoreError
    from domain_state.stores.memory import InMemoryStore

    with pytest.raises(UnsupportedLedgerStoreError):
        StoreMirrorLedger(InMemoryStore())
    with pytest.raises(UnsupportedLedgerStoreError):
        StoreDeadLetters(InMemoryStore())
