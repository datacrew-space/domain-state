"""A turn lock that can be renewed, so its expiry doubles as the turn's persisted heartbeat (contract section 4).

`domain_state.ports.TurnLock` has only `acquire` and `release`. A host that wants the turn module needs a lock
that also renews; the Redis `SET NX PX` or database-row lock it already runs gets one more call, `renew`.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Protocol, runtime_checkable

from domain_state.ports import InspectableTurnLock
from domain_state.turns import InMemoryTurnLock


@runtime_checkable
class RenewableTurnLock(InspectableTurnLock, Protocol):
    """An `InspectableTurnLock` (`holder`: who holds a key, for `DomainService.turn_holder`) that also renews."""

    async def renew(self, key: str, token: str, *, ttl: timedelta, now: datetime) -> bool:
        """Move the expiry of `key` to `now + ttl` if `token` still holds it. False when it does not (the lock
        lapsed and may have been taken by another holder)."""
        ...


class RenewableInMemoryTurnLock(InMemoryTurnLock):
    """Single-process reference `RenewableTurnLock`."""

    async def renew(self, key: str, token: str, *, ttl: timedelta, now: datetime) -> bool:
        async with self._lock:
            held = self._held.get(key)
            if held is None or held[0] != token or held[1] <= now:
                return False
            self._held[key] = (token, now + ttl)
            return True
