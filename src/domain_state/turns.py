"""R17b turn lock: one turn at a time per aggregate, so an agent turn and an orchestrator turn never interleave.

`TurnLock` (in `ports`) is the port; `InMemoryTurnLock` is the single-process reference. A multi-process host
needs a shared lock (a Redis `SET NX PX`, a row with an expiry) behind the same two calls. The lock gates
turns, not writes: mutations never consult it, and non-agent writers stay protected by version checks.
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta


@dataclass(frozen=True)
class Turn:
    """A held turn. `token` identifies this holder; `expires_at` is when a crashed holder stops blocking."""

    key: str
    token: str
    expires_at: datetime


class InMemoryTurnLock:
    """Reference `TurnLock`: a dict of key -> (token, expiry) under an asyncio lock."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._held: dict[str, tuple[str, datetime]] = {}

    async def acquire(self, key: str, *, ttl: timedelta, now: datetime) -> str | None:
        async with self._lock:
            held = self._held.get(key)
            if held is not None and held[1] > now:
                return None
            token = uuid.uuid4().hex
            self._held[key] = (token, now + ttl)
            return token

    async def release(self, key: str, token: str) -> None:
        async with self._lock:
            held = self._held.get(key)
            if held is not None and held[0] == token:
                del self._held[key]

    async def holder(self, key: str, *, now: datetime) -> str | None:
        async with self._lock:
            held = self._held.get(key)
            if held is None or held[1] <= now:
                return None
            return held[0]
