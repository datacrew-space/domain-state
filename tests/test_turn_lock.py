"""R17b: a per-aggregate turn lock so an agent turn and an orchestrator turn never interleave."""

from __future__ import annotations

from datetime import timedelta

import pytest

from domain_state.errors import NotFoundError, TurnInProgressError, TurnLockNotInspectableError
from domain_state.ports import AllowAllAuthorizer
from domain_state.service import DomainService
from domain_state.turns import InMemoryTurnLock
from examples import estimate_domain
from tests.conftest import AGENT, EDITOR, OWNER, ctx


async def test_a_second_concurrent_turn_is_refused_with_409(estimates, estimate):
    async with estimates.turn("estimate", estimate, AGENT):
        with pytest.raises(TurnInProgressError) as err:
            async with estimates.turn("estimate", estimate, EDITOR):
                pass
    assert err.value.http_status == 409 and err.value.retryable


async def test_the_lock_is_released_when_the_turn_ends(estimates, estimate):
    async with estimates.turn("estimate", estimate, AGENT):
        pass
    async with estimates.turn("estimate", estimate, EDITOR):
        pass


async def test_the_lock_is_released_when_the_turn_raises(estimates, estimate):
    with pytest.raises(RuntimeError):
        async with estimates.turn("estimate", estimate, AGENT):
            raise RuntimeError("agent crashed mid-turn")
    async with estimates.turn("estimate", estimate, EDITOR):
        pass


async def test_a_crashed_holder_expires_after_the_ttl(store, clock, estimate):
    service = DomainService(
        estimate_domain.domain, store, AllowAllAuthorizer(), clock=clock, turn_ttl=timedelta(minutes=2)
    )
    held = service.turn("estimate", estimate, AGENT)
    await held.__aenter__()  # the holder dies without ever leaving the turn
    with pytest.raises(TurnInProgressError):
        async with service.turn("estimate", estimate, EDITOR):
            pass
    clock.advance(minutes=3)
    async with service.turn("estimate", estimate, EDITOR) as turn:
        assert turn.expires_at == clock.now() + timedelta(minutes=2)


async def test_turns_on_different_aggregates_do_not_contend(estimates, estimate):
    other = (await estimates.create("estimate", {"title": "Bath"}, ctx())).aggregate_id
    async with estimates.turn("estimate", estimate, AGENT), estimates.turn("estimate", other, EDITOR):
        pass


async def test_mutations_are_unaffected_by_a_turn(estimates, estimate):
    async with estimates.turn("estimate", estimate, AGENT):
        await estimates.create_item("estimate", estimate, "line_items", {"title": "by agent"}, ctx(AGENT))
        # The lock gates turns, not writes: a non-agent writer still relies on version checks (R17b).
        await estimates.update_root("estimate", estimate, {"title": "renamed"}, ctx(OWNER, base_version=2))
    assert (await estimates.get("estimate", estimate, OWNER)).version == 3


async def test_a_turn_on_an_unknown_aggregate_is_not_found(estimates):
    with pytest.raises(NotFoundError):
        async with estimates.turn("estimate", "missing", AGENT):
            pass


async def test_in_memory_lock_only_releases_its_own_holder(clock):
    lock = InMemoryTurnLock()
    first = await lock.acquire("k", ttl=timedelta(minutes=1), now=clock.now())
    assert first is not None
    assert await lock.acquire("k", ttl=timedelta(minutes=1), now=clock.now()) is None
    await lock.release("k", "someone-else")
    assert await lock.acquire("k", ttl=timedelta(minutes=1), now=clock.now()) is None
    await lock.release("k", first)
    assert await lock.acquire("k", ttl=timedelta(minutes=1), now=clock.now()) is not None


async def test_turn_holder_names_the_current_holder_and_nothing_once_it_is_gone(estimates, estimate, clock):
    assert await estimates.turn_holder("estimate", estimate) is None
    held = await estimates.begin_turn("estimate", estimate, AGENT)
    assert await estimates.turn_holder("estimate", estimate) == held.token
    await estimates.end_turn("estimate", estimate, held.token, AGENT)
    assert await estimates.turn_holder("estimate", estimate) is None


async def test_turn_holder_needs_a_lock_that_can_report_its_holder(store, clock, estimate):
    class Opaque:
        async def acquire(self, key, *, ttl, now):
            return "t"

        async def release(self, key, token):
            return None

    service = DomainService(estimate_domain.domain, store, AllowAllAuthorizer(), clock=clock, turn_lock=Opaque())
    with pytest.raises(TurnLockNotInspectableError):
        await service.turn_holder("estimate", estimate)
