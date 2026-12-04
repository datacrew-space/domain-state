"""The issuer's signing keys for an async callback, from crew-auth.

The key set, its fetch and its cached copy are crew-auth's `JwksCache`; nothing here parses, stores or expires keys.
crew-auth's cache is synchronous and was written for a verifier that is called from a worker thread. A public sign-in
callback needs three things it does not do by itself, and they are all about waiting, not about keys:

- the fetch runs on this client's own two threads, never the server's shared threadpool, so a key server that hangs
  cannot slow any other request;
- concurrent callers share one fetch (one attempt, one deadline) instead of each waiting their turn on the cache's
  lock, and the total wait is bounded, since a server that trickles bytes slips past a per-read timeout;
- an unknown `kid` refreshes the key set at most once per interval, so a stream of made-up key ids cannot make the
  issuer's server the target (crew-auth's own verifier refreshes on every miss).

A key set that cannot be fetched is `KeySetUnavailableError` (a 503, not a verdict on the token); a `kid` the
issuer's keys do not hold is `UnknownKeyError` (a 401).
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from typing import Any

import jwt
from crew_auth import TrustStoreUnavailableError
from crew_auth.jwks import JwksCache, key_for_kid

logger = logging.getLogger(__name__)

DEFAULT_DEADLINE_SECONDS = 6.0
"""The longest a callback waits for the key set: a little over crew-auth's own 5 second request timeout."""
DEFAULT_REFRESH_SECONDS = 60.0


class KeySetUnavailableError(Exception):
    """The issuer's key set could not be fetched in time and is not cached."""


class UnknownKeyError(Exception):
    """The token names a key the issuer's key set does not hold, or names none."""


class CrewAuthKeys:
    def __init__(
        self,
        jwks_url: str,
        *,
        deadline: float = DEFAULT_DEADLINE_SECONDS,
        refresh_interval: float = DEFAULT_REFRESH_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.cache = JwksCache(jwks_url)
        self._deadline = deadline
        self._refresh_interval = refresh_interval
        self._clock = clock
        self._executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="signin-keys")
        self._flights: dict[bool, asyncio.Future[dict[str, Any]]] = {}
        self._last_fetch: float | None = None

    async def signing_key(self, token: str) -> Any:
        """The issuer's public key for `token`'s `kid`."""
        kid = _key_id(token)
        key = key_for_kid(await self._document(force=False), kid)
        if key is None and self._refresh_due():
            key = key_for_kid(await self._document(force=True), kid)
        if key is None:
            raise UnknownKeyError("no such key")
        return key

    def _refresh_due(self) -> bool:
        return self._last_fetch is None or self._clock() - self._last_fetch >= self._refresh_interval

    async def _document(self, *, force: bool) -> dict[str, Any]:
        flight = self._flights.get(force)
        if flight is None:
            flight = asyncio.ensure_future(self._fetch(force))
            self._flights[force] = flight
            flight.add_done_callback(partial(self._landed, force))
        try:
            return await asyncio.wait_for(asyncio.shield(flight), timeout=self._deadline)
        except TimeoutError as err:
            logger.warning("the issuer's key set did not answer within %.1f seconds", self._deadline)
            raise KeySetUnavailableError("the key server did not answer in time") from err

    def _landed(self, force: bool, flight: asyncio.Future[dict[str, Any]]) -> None:
        self._flights.pop(force, None)
        if not flight.cancelled():
            flight.exception()  # read it, so a flight nobody was still waiting for does not log as unretrieved

    async def _fetch(self, force: bool) -> dict[str, Any]:
        loop = asyncio.get_running_loop()
        fetched_before = self.cache.fetched_at
        try:
            document = await loop.run_in_executor(self._executor, partial(self.cache.get, force=force))
        except TrustStoreUnavailableError as err:
            logger.warning("the issuer's key set could not be fetched (%s)", err.reason)
            raise KeySetUnavailableError("the key server could not be reached") from err
        if self.cache.fetched_at != fetched_before:  # the cache really went to the server, not to its copy
            self._last_fetch = self._clock()
        return document


def _key_id(token: str) -> str:
    try:
        kid = jwt.get_unverified_header(token).get("kid")
    except jwt.PyJWTError as err:
        raise UnknownKeyError("no readable header") from err
    if not isinstance(kid, str) or not kid:
        raise UnknownKeyError("no key id")
    return kid
