"""The memory lock against the renewable-lock contract, which any host lock must also pass."""

from __future__ import annotations

from agent_kit.testing.locks import make_renewable_lock_contract_tests
from agent_kit.turns import RenewableInMemoryTurnLock

test_memory_lock_meets_the_contract = make_renewable_lock_contract_tests(RenewableInMemoryTurnLock)


class _IgnoresExpiry(RenewableInMemoryTurnLock):
    async def holder(self, key, *, now):
        held = self._held.get(key)
        return None if held is None else held[0]


def test_the_suite_catches_a_lock_whose_holder_ignores_expiry():
    broken = make_renewable_lock_contract_tests(_IgnoresExpiry)
    try:
        broken("holder_is_none_once_the_lock_lapsed")
    except AssertionError:
        return
    raise AssertionError("the contract suite accepted a lock that reports a lapsed holder")
