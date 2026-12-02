"""Contract tests for `RenewableTurnLock` implementations (contract section 4, rule 3).

A host that brings its own lock (Redis, a database row) runs the same checks against it:

    test_my_lock = make_renewable_lock_contract_tests(lambda: MyLock(...))

Time is passed in by the checks (`now`), so a backend must honour the `now` it is given rather than its own clock.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime, timedelta

import pytest

from agent_kit.turns.locks import RenewableTurnLock

LockFactory = Callable[[], RenewableTurnLock]
NOW = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)
TTL = timedelta(seconds=30)


async def holder_is_the_token_of_the_taker(lock: RenewableTurnLock) -> None:
    assert await lock.holder("k", now=NOW) is None
    token = await lock.acquire("k", ttl=TTL, now=NOW)
    assert token is not None
    assert await lock.holder("k", now=NOW) == token
    assert await lock.holder("other", now=NOW) is None


async def holder_is_none_once_the_lock_is_released(lock: RenewableTurnLock) -> None:
    token = await lock.acquire("k", ttl=TTL, now=NOW)
    assert token is not None
    await lock.release("k", "someone-else")
    assert await lock.holder("k", now=NOW) == token, "a stranger's release frees nothing"
    await lock.release("k", token)
    assert await lock.holder("k", now=NOW) is None


async def holder_is_none_once_the_lock_lapsed(lock: RenewableTurnLock) -> None:
    assert await lock.acquire("k", ttl=TTL, now=NOW) is not None
    assert await lock.holder("k", now=NOW + TTL - timedelta(seconds=1)) is not None
    assert await lock.holder("k", now=NOW + TTL) is None


async def renew_moves_the_expiry_that_holder_reports(lock: RenewableTurnLock) -> None:
    token = await lock.acquire("k", ttl=TTL, now=NOW)
    assert token is not None
    later = NOW + timedelta(seconds=25)
    assert await lock.renew("k", token, ttl=TTL, now=later)
    assert await lock.holder("k", now=NOW + timedelta(seconds=40)) == token
    assert not await lock.renew("k", "someone-else", ttl=TTL, now=later)
    assert await lock.holder("k", now=NOW + TTL + timedelta(seconds=26)) is None


async def a_lapsed_lock_cannot_be_renewed_and_the_new_holder_is_reported(lock: RenewableTurnLock) -> None:
    first = await lock.acquire("k", ttl=TTL, now=NOW)
    assert first is not None
    after = NOW + TTL + timedelta(seconds=1)
    assert not await lock.renew("k", first, ttl=TTL, now=after)
    second = await lock.acquire("k", ttl=TTL, now=after)
    assert second is not None and second != first
    assert await lock.holder("k", now=after) == second


async def holder_does_not_take_or_extend_the_lock(lock: RenewableTurnLock) -> None:
    assert await lock.holder("k", now=NOW) is None
    assert await lock.acquire("k", ttl=TTL, now=NOW) is not None, "asking must not have taken it"
    assert await lock.holder("k", now=NOW + timedelta(seconds=20)) is not None
    assert await lock.holder("k", now=NOW + TTL) is None, "asking must not have extended it"


LockCheck = Callable[[RenewableTurnLock], Awaitable[None]]
CHECKS: Sequence[LockCheck] = (
    holder_is_the_token_of_the_taker,
    holder_is_none_once_the_lock_is_released,
    holder_is_none_once_the_lock_lapsed,
    renew_moves_the_expiry_that_holder_reports,
    a_lapsed_lock_cannot_be_renewed_and_the_new_holder_is_reported,
    holder_does_not_take_or_extend_the_lock,
)


def make_renewable_lock_contract_tests(factory: LockFactory) -> Callable[[str], None]:
    """A test function parametrised over the lock checks; each runs against a fresh lock from `factory`."""
    by_name = {check.__name__: check for check in CHECKS}

    @pytest.mark.parametrize("name", list(by_name))
    def test_renewable_lock_contract(name: str) -> None:
        asyncio.run(by_name[name](factory()))

    return test_renewable_lock_contract
