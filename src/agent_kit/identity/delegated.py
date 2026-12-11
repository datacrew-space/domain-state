"""The per-session delegated token (`dcd_`): minted at sign-in, kept with the person's session, refreshed in its
window, and accepted by the app's API as the user mdrag says it belongs to (issue #90).

Two halves, both built on crew-auth's `DelegatedTokenClient` and neither tied to an agent runtime:

- `SessionDelegations` is the app's side. `sign_in` trades the person's credential for a `dcd_` and keeps it by user
  id; a turn takes `session_for(user_id)` (a `DelegatedTokenSource`) and hands the token to its provider.
- `accepting_delegated_tokens` wraps the app's identity provider so a bearer that starts with `dcd_` is resolved by
  asking mdrag (`GET /api/v1/users/me`), and anything else still goes to the app's own provider. The `Identity` it
  makes is the user's own (their id and scope), never a bypass: it carries no run id.

mdrag is the one place that decides who a `dcd_` belongs to; the answer is not cached, so a revoked token stops
working at once. An anonymous answer (the zeroed record) is a refusal, never a user.

The token is a secret. It is held in a `SecretStr`, absent from every `repr`, log line and exception text here.
The client's calls block, so they run off the event loop (`asyncio.to_thread`), each with the client's deadline.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
import uuid
from collections.abc import Callable

from crew_auth import (
    AnonymousCallerError,
    DelegatedToken,
    DelegatedTokenClient,
    DelegatedTokenError,
    DelegatedTokenExpiredError,
    DelegatedTokenRefreshExpiredError,
    MdragResponseError,
    MdragUnavailableError,
)
from crew_auth.constants import DELEGATED_TOKEN_PREFIX, SUBJECT_DC_TOKEN
from fastapi import APIRouter
from pydantic import SecretStr

from agent_kit.identity.port import (
    Identity,
    IdentityProvider,
    IdentityRejectedError,
    IdentityUnavailableError,
    require_stable_id,
)
from agent_kit.port.delegation import DelegationRefusal, DelegationRefusedError, DelegationUnavailableError

logger = logging.getLogger(__name__)

DEFAULT_REFRESH_MARGIN = 120.0
"""Seconds before expiry at which a session starts refreshing its token."""
_FOREVER = math.inf


def _is_mdrag_down(err: DelegatedTokenError) -> bool:
    """mdrag could not give a verdict: unreachable, a 5xx, or a 2xx with a body that is not the protocol's."""
    if isinstance(err, MdragUnavailableError):
        return True
    return isinstance(err, MdragResponseError) and (err.status is None or err.status >= 500 or err.status < 300)


def _refusal(err: DelegatedTokenError) -> DelegationRefusal:
    if isinstance(err, AnonymousCallerError):
        return DelegationRefusal.anonymous
    if isinstance(err, DelegatedTokenExpiredError):
        return DelegationRefusal.expired
    if isinstance(err, DelegatedTokenRefreshExpiredError):
        return DelegationRefusal.refresh_expired
    return DelegationRefusal.refused


class DelegatedSession:
    """One person's token. `token()` is what a turn takes: the token, refreshed first when it is inside its margin."""

    def __init__(
        self,
        client: DelegatedTokenClient,
        token: DelegatedToken,
        *,
        user_id: str,
        refresh_margin: float,
        clock: Callable[[], float],
        on_dead: Callable[[DelegatedSession], None],
    ) -> None:
        self._client = client
        self._token = token
        self.user_id = user_id
        self._margin = refresh_margin
        self._clock = clock
        self._on_dead = on_dead
        self._lock = asyncio.Lock()
        self._dead: DelegationRefusal | None = None

    def __repr__(self) -> str:
        return f"DelegatedSession(user_id={self.user_id!r}, token=<redacted>)"

    async def token(self) -> SecretStr:
        """A token with time left. Raises `DelegationRefusedError` once the session can no longer act (it is then
        dropped from its `SessionDelegations`: the person signs in again), and `DelegationUnavailableError` when
        mdrag cannot be asked and the token has already run out."""
        async with self._lock:
            if self._dead is not None:
                raise DelegationRefusedError(self._dead)
            left = self._token.seconds_left(self._clock())
            if left > self._margin:
                return SecretStr(self._token.reveal())
            try:
                self._token = await asyncio.to_thread(self._client.refresh, self._token)
            except DelegatedTokenError as err:
                if _is_mdrag_down(err):
                    if left > 0:
                        logger.warning("a delegated token could not be refreshed (mdrag is unavailable); using it")
                        return SecretStr(self._token.reveal())
                    raise DelegationUnavailableError("mdrag could not be reached to refresh the token") from None
                self._dead = _refusal(err)
                logger.warning("a delegated token could not be refreshed: %s", err.reason)
                self._on_dead(self)
                raise DelegationRefusedError(self._dead) from None
            return SecretStr(self._token.reveal())


class SessionDelegations:
    """The delegated tokens of an app's signed-in people, one session per user id (a new sign-in replaces the old).

    `client` and `clock` must agree: the token's expiry is on the client's clock, so pass the same `clock` to both
    (`time.monotonic` by default, as the client's own default)."""

    def __init__(
        self,
        client: DelegatedTokenClient,
        *,
        actor: str,
        refresh_margin: float = DEFAULT_REFRESH_MARGIN,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if refresh_margin < 0:
            raise ValueError("refresh_margin may not be negative")
        self._client = client
        self._actor = actor
        self._margin = refresh_margin
        self._clock = clock
        self._sessions: dict[str, DelegatedSession] = {}

    @property
    def client(self) -> DelegatedTokenClient:
        return self._client

    def __repr__(self) -> str:
        return f"SessionDelegations(actor={self._actor!r}, sessions={len(self._sessions)})"

    async def sign_in(
        self, subject_token: str | SecretStr, *, subject_token_type: str = SUBJECT_DC_TOKEN
    ) -> DelegatedSession:
        """Trade the person's credential for a `dcd_` and keep it. The user is the one mdrag says the token is for.

        Raises `DelegationRefusedError` (`anonymous` when mdrag resolves the credential to no user, `refused` for
        any other refusal) and `DelegationUnavailableError` when mdrag cannot be reached."""
        subject = subject_token.get_secret_value() if isinstance(subject_token, SecretStr) else subject_token
        try:
            token = await asyncio.to_thread(
                self._client.exchange,
                subject,
                actor=self._actor,
                agent_run_id=uuid.uuid4().hex,
                subject_token_type=subject_token_type,
            )
            identity = await asyncio.to_thread(self._client.whoami, token)
        except DelegatedTokenError as err:
            if _is_mdrag_down(err):
                raise DelegationUnavailableError("mdrag could not be reached to sign in") from None
            logger.warning("sign-in refused: %s", err.reason)
            raise DelegationRefusedError(_refusal(err)) from None
        try:
            user_id = require_stable_id(identity.user_id)
        except IdentityRejectedError:
            logger.warning("sign-in refused: mdrag's user id cannot serve as an immutable id")
            raise DelegationRefusedError(DelegationRefusal.refused) from None
        session = DelegatedSession(
            self._client,
            token,
            user_id=user_id,
            refresh_margin=self._margin,
            clock=self._clock,
            on_dead=self._drop,
        )
        self._sessions[user_id] = session
        return session

    def session_for(self, user_id: str) -> DelegatedSession:
        """The person's session, or `DelegationRefusedError(missing)`."""
        try:
            return self._sessions[user_id]
        except KeyError:
            raise DelegationRefusedError(DelegationRefusal.missing) from None

    def sign_out(self, user_id: str) -> None:
        self._sessions.pop(user_id, None)

    def _drop(self, session: DelegatedSession) -> None:
        if self._sessions.get(session.user_id) is session:
            del self._sessions[session.user_id]


class DelegatedTokenIdentity(IdentityProvider):
    """Resolves a `dcd_` by asking mdrag who it belongs to."""

    def __init__(self, client: DelegatedTokenClient) -> None:
        self._client = client

    def authenticate(self, token: str) -> Identity:
        # `whoami` only reads the value; the actor, run and expiry here are placeholders, mdrag's answer decides.
        probe = DelegatedToken(token, actor="", agent_run_id="", expires_at=_FOREVER)
        try:
            who = self._client.whoami(probe)
        except DelegatedTokenError as err:
            if _is_mdrag_down(err):
                logger.warning("mdrag could not resolve a delegated token (%s)", err.reason)
                raise IdentityUnavailableError("mdrag could not be asked who the token belongs to") from None
            raise IdentityRejectedError("delegated token refused") from None
        # The user's own id and scope, as for their own sign-in. The run id mdrag reports is never copied onto the
        # principal: a principal with a run id skips the scope check.
        user_id = require_stable_id(who.user_id)
        return Identity(actor_id=user_id, scope=user_id, agent=True)


class _AcceptingDelegatedTokens(IdentityProvider):
    def __init__(self, base: IdentityProvider, delegated: IdentityProvider) -> None:
        self._base = base
        self._delegated = delegated

    def authenticate(self, token: str) -> Identity:
        if token.startswith(DELEGATED_TOKEN_PREFIX):
            return self._delegated.authenticate(token)
        return self._base.authenticate(token)

    def routes(self) -> APIRouter | None:
        return self._base.routes()


def accepting_delegated_tokens(base: IdentityProvider, client: DelegatedTokenClient) -> IdentityProvider:
    """`base`, plus `dcd_` bearers resolved through mdrag. Every other token still goes to `base`."""
    return _AcceptingDelegatedTokens(base, DelegatedTokenIdentity(client))
