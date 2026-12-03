"""Outbox (R32, R36): projections and event publishing are written with the commit and delivered after it,
so a failing consumer never fails the domain write and a relay replays what was not delivered."""

from __future__ import annotations

from datetime import timedelta

import pytest

from domain_state.errors import VersionConflictError
from domain_state.ports import AllowAllAuthorizer, OutboxStore
from domain_state.service import DomainService
from domain_state.stores.memory import InMemoryStore
from domain_state.stores.sqlite import SqliteStore
from examples import estimate_domain
from tests.conftest import OWNER, ctx
from tests.mongo_support import MONGO, mongo_store
from tests.postgres_support import POSTGRES, postgres_store


@pytest.fixture(params=["memory", "sqlite", POSTGRES, MONGO])
async def store(request, tmp_path):
    """Every outbox behaviour holds for each adapter that implements OutboxStore."""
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
