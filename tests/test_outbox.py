"""Outbox (R32, R36): projections and event publishing are written with the commit and delivered after it,
so a failing consumer never fails the domain write and a relay replays what was not delivered."""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest

from domain_state.errors import VersionConflictError
from domain_state.ports import AllowAllAuthorizer, IncompleteOutboxStoreError, OutboxStore
from domain_state.service import DomainService
from domain_state.stores.memory import InMemoryStore
from domain_state.stores.sqlite import SqliteStore
from examples import estimate_domain
from tests.conftest import OWNER, ctx
from tests.postgres_support import POSTGRES, postgres_store


@pytest.fixture(params=["memory", "sqlite", POSTGRES])
async def store(request, tmp_path):
    """Every outbox behaviour holds for each adapter that implements OutboxStore."""
    if request.param == "postgres":
        async with postgres_store() as pg:
            yield pg
    elif request.param == "memory":
        yield InMemoryStore()
    else:
        yield SqliteStore(str(tmp_path / "state.db"))


class FlakySink:
    def __init__(self, failures: int) -> None:
        self.failures = failures
        self.batches: list[list[str]] = []

    async def publish(self, frames) -> None:
        if self.failures > 0:
            self.failures -= 1
            raise ConnectionError("broker down")
        self.batches.append([f.type for f in frames])


def _service(store, clock, **kwargs) -> DomainService:
    return DomainService(estimate_domain.domain, store, AllowAllAuthorizer(), clock=clock, **kwargs)


async def test_a_failing_sink_does_not_fail_the_write_and_the_relay_delivers_later(store, clock):
    sink = FlakySink(failures=1)
    service = _service(store, clock, event_sink=sink)
    result = await service.create("estimate", {"title": "K"}, ctx())
    assert any("outbox" in w for w in result.warnings)
    assert (await service.get("estimate", result.aggregate_id, OWNER)).version == 1
    assert sink.batches == []

    clock.advance(minutes=6)  # the commit-time attempt holds the row for its lease
    report = await service.relay_outbox()
    assert len(report.delivered) == 1 and report.failed == {}
    assert sink.batches == [["aggregate_created"]]
    assert (await service.relay_outbox()).delivered == []


async def test_delivered_entries_are_marked_done(store, clock):
    sink = FlakySink(failures=0)
    service = _service(store, clock, event_sink=sink)
    await service.create("estimate", {"title": "K"}, ctx())
    assert sink.batches == [["aggregate_created"]]
    assert await store.claim_outbox(clock.now()) == []


async def test_a_relay_failure_is_retried_after_the_lease(store, clock):
    sink = FlakySink(failures=2)
    service = _service(store, clock, event_sink=sink)
    await service.create("estimate", {"title": "K"}, ctx())
    clock.advance(minutes=6)
    report = await service.relay_outbox(lease=timedelta(minutes=1))
    assert report.delivered == [] and len(report.failed) == 1
    assert (await service.relay_outbox()).failed == {}  # still leased: nothing claimed
    clock.advance(minutes=2)
    assert len((await service.relay_outbox()).delivered) == 1
    assert sink.batches == [["aggregate_created"]]


async def test_outbox_entries_commit_atomically_with_the_state(store, clock):
    sink = FlakySink(failures=0)
    service = _service(store, clock, event_sink=sink)
    agg = (await service.create("estimate", {"title": "K"}, ctx())).aggregate_id

    async def rival() -> None:
        await service.update_root("estimate", agg, {"title": "rival"}, ctx(base_version=1))

    store.run_before_next_commit(rival)
    # A strict update that loses the CAS race writes nothing, so it leaves no outbox entry behind.
    with pytest.raises(VersionConflictError):
        await service.update_root("estimate", agg, {"title": "mine"}, ctx(base_version=1))
    assert sink.batches == [["aggregate_created"], ["root_updated"]]
    assert await store.claim_outbox(clock.now()) == []


async def test_no_outbox_entry_without_a_consumer(store, clock):
    service = _service(store, clock)
    await service.create("estimate", {"title": "K"}, ctx())
    assert await store.claim_outbox(clock.now()) == []


def test_the_store_is_an_outbox_store(store):
    assert isinstance(store, OutboxStore)


# --- claim-before-deliver, attempt cap, dead letters (#26) ---------------------------------------------------


class GatedSink:
    """Blocks inside `publish` until released, to hold a delivery in flight."""

    def __init__(self) -> None:
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.batches: list[list[str]] = []

    async def publish(self, frames) -> None:
        self.entered.set()
        await self.release.wait()
        self.batches.append([f.type for f in frames])


async def test_the_relay_does_not_deliver_a_row_whose_commit_time_delivery_is_in_flight(store, clock):
    sink = GatedSink()
    service = _service(store, clock, event_sink=sink)
    writer = asyncio.create_task(service.create("estimate", {"title": "K"}, ctx()))
    await sink.entered.wait()
    report = await service.relay_outbox()  # lands mid-delivery, as a 5s relay tick routinely does
    assert report.delivered == [] and report.failed == {}
    sink.release.set()
    await writer
    assert sink.batches == [["aggregate_created"]]  # one delivery for the one claim
    clock.advance(minutes=10)
    assert (await service.relay_outbox()).delivered == []


async def test_two_relays_racing_for_one_row_deliver_it_once(store, clock):
    sink = FlakySink(failures=1)
    service = _service(store, clock, event_sink=sink)
    await service.create("estimate", {"title": "K"}, ctx())  # delivery failed: the row is waiting
    clock.advance(minutes=6)
    first, second = await asyncio.gather(service.relay_outbox(), service.relay_outbox())
    assert sorted(len(r.delivered) for r in (first, second)) == [0, 1]
    assert sink.batches == [["aggregate_created"]]


async def test_a_crash_mid_delivery_leaves_the_row_claimable_after_the_lease(store, clock):
    class Crash(BaseException):
        """Stands in for a killed worker: not an Exception, so nothing catches it."""

    class CrashingSink:
        def __init__(self) -> None:
            self.crash = True
            self.batches: list[list[str]] = []

        async def publish(self, frames) -> None:
            if self.crash:
                raise Crash
            self.batches.append([f.type for f in frames])

    sink = CrashingSink()
    service = _service(store, clock, event_sink=sink)
    with pytest.raises(Crash):
        await service.create("estimate", {"title": "K"}, ctx())
    sink.crash = False
    assert (await service.relay_outbox()).delivered == []  # lease still held: the dead worker may be alive
    clock.advance(minutes=6)
    assert len((await service.relay_outbox()).delivered) == 1
    assert sink.batches == [["aggregate_created"]]


async def test_a_poison_entry_is_parked_at_the_cap_and_reported_not_dropped(store, clock):
    sink = FlakySink(failures=10**6)
    service = _service(store, clock, event_sink=sink, outbox_max_attempts=3)
    await service.create("estimate", {"title": "K"}, ctx())  # attempt 1, inline
    for _ in range(2):  # attempts 2 and 3, by the relay
        clock.advance(minutes=6)
        report = await service.relay_outbox()
        assert len(report.failed) == 1 and report.dead == []
    assert await service.dead_outbox() == []
    clock.advance(minutes=6)
    report = await service.relay_outbox()
    assert report.delivered == [] and report.failed == {} and len(report.dead) == 1
    [dead] = await service.dead_outbox()
    assert (dead.id, dead.attempts) == (report.dead[0], 3)
    assert dead.last_error == "frames: ConnectionError: broker down"
    clock.advance(minutes=60)
    assert (await service.relay_outbox()).dead == []  # parked once, and never retried on its own


async def test_a_dead_entry_is_replayed_by_hand_and_delivered(store, clock):
    sink = FlakySink(failures=1)
    service = _service(store, clock, event_sink=sink, outbox_max_attempts=1)
    await service.create("estimate", {"title": "K"}, ctx())
    clock.advance(minutes=6)
    [dead_id] = (await service.relay_outbox()).dead
    assert await service.replay_dead_outbox([dead_id]) == [dead_id]
    assert await service.dead_outbox() == []
    report = await service.relay_outbox()
    assert report.delivered == [dead_id] and sink.batches == [["aggregate_created"]]


async def test_the_relay_cap_can_be_set_per_call(store, clock):
    sink = FlakySink(failures=10**6)
    service = _service(store, clock, event_sink=sink)
    await service.create("estimate", {"title": "K"}, ctx())
    clock.advance(minutes=6)
    assert len((await service.relay_outbox(max_attempts=1)).dead) == 1


class LeakySink:
    """A consumer whose exception text carries credentials, as an HTTP client's often does (URL userinfo, a
    query-string token, an echoed Authorization header)."""

    def __init__(self, message: str) -> None:
        self.message = message

    async def publish(self, frames) -> None:
        raise ConnectionError(self.message)


SECRETS = ("hunter2", "qs-secret-123", "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1In0.c2lnbmF0dXJl", "sk-live-abcdef", "pw-xyz")


async def test_a_failure_never_stores_or_returns_a_credential_from_the_exception(store, clock):
    message = (
        "POST https://svc:hunter2@mdrag.example/ingest?collection=c&access_token=qs-secret-123 failed; "
        "headers={'Authorization': 'Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1In0.c2lnbmF0dXJl', "
        "'x-api-key': 'sk-live-abcdef'} password=pw-xyz"
    )
    service = _service(store, clock, event_sink=LeakySink(message), outbox_max_attempts=1)
    result = await service.create("estimate", {"title": "K"}, ctx())
    clock.advance(minutes=6)
    report = await service.relay_outbox()
    [dead] = await service.dead_outbox()
    for text in (*result.warnings, *report.failed.values(), dead.last_error):
        assert not any(secret in text for secret in SECRETS), text
    assert dead.last_error.startswith("frames: ConnectionError: POST https://")  # still says what failed
    assert "mdrag.example/ingest" in dead.last_error


async def test_a_huge_exception_message_is_truncated_before_it_is_stored(store, clock):
    service = _service(store, clock, event_sink=LeakySink("x" * 100_000), outbox_max_attempts=1)
    await service.create("estimate", {"title": "K"}, ctx())
    clock.advance(minutes=6)
    await service.relay_outbox()
    [dead] = await service.dead_outbox()
    assert len(dead.last_error) <= 2_000


class PreDeadLetterStore:
    """A custom store written against the 0.0.x `OutboxStore`: it claims and marks done, but has none of the
    dead-letter methods. It used to stop matching `OutboxStore` silently, and the service then published frames
    straight to the sink with no outbox and no mirror."""

    def __init__(self) -> None:
        self._inner = InMemoryStore()

    def __getattr__(self, name: str):
        if name in {"record_outbox_failures", "park_exhausted_outbox", "dead_outbox", "replay_dead_outbox"}:
            raise AttributeError(name)
        return getattr(self._inner, name)

    async def claim_outbox(self, now, **kwargs):
        return await self._inner.claim_outbox(now, **kwargs)

    async def mark_outbox_done(self, entry_ids):
        await self._inner.mark_outbox_done(entry_ids)


def test_a_store_with_part_of_the_outbox_protocol_is_refused_naming_what_is_missing(clock):
    with pytest.raises(IncompleteOutboxStoreError) as caught:
        _service(PreDeadLetterStore(), clock, event_sink=FlakySink(failures=0))
    for name in ("record_outbox_failures", "park_exhausted_outbox", "dead_outbox", "replay_dead_outbox"):
        assert name in str(caught.value)
    assert caught.value.missing == [
        "dead_outbox",
        "park_exhausted_outbox",
        "record_outbox_failures",
        "replay_dead_outbox",
    ]
    assert "claim_outbox" not in caught.value.missing


class NoOutboxStore:
    """A store with no outbox at all is still allowed: the service falls back to publishing frames directly."""

    def __init__(self) -> None:
        self._inner = InMemoryStore()

    async def load(self, aggregate_id):
        return await self._inner.load(aggregate_id)

    async def commit(self, commit):
        await self._inner.commit(commit)

    async def read_frames(self, aggregate_id, since_version):
        return await self._inner.read_frames(aggregate_id, since_version)

    async def get_op_record(self, key, op_id, now):
        return await self._inner.get_op_record(key, op_id, now)


async def test_a_store_with_no_outbox_methods_still_falls_back_to_direct_publishing(clock):
    sink = FlakySink(failures=0)
    service = _service(NoOutboxStore(), clock, event_sink=sink)
    await service.create("estimate", {"title": "K"}, ctx())
    assert sink.batches == [["aggregate_created"]]


class CountingStore(InMemoryStore):
    def __init__(self) -> None:
        super().__init__()
        self.failure_writes: list[dict[str, str]] = []

    async def record_outbox_failures(self, errors):
        self.failure_writes.append(dict(errors))
        await super().record_outbox_failures(errors)


async def test_a_clean_delivery_records_no_failures(clock):
    store = CountingStore()
    service = _service(store, clock, event_sink=FlakySink(failures=0))
    await service.create("estimate", {"title": "K"}, ctx())
    assert store.failure_writes == []
