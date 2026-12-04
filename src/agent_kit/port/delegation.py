"""The delegated-token port: what a turn needs from a user's session, and why it can be refused.

A person's session holds a delegated token (`dcd_`) that mdrag minted for them. Each turn is handed that token, so
the agent acts as the person for mdrag and for the app's own API. Nothing here knows how a token is minted or
refreshed (that is `agent_kit.identity.SessionDelegations`) or which agent runtime receives it.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Protocol, runtime_checkable

from pydantic import SecretStr


class DelegationRefusal(StrEnum):
    """Why no delegated token could be handed to a turn. Safe to show a person: it says what to do next."""

    missing = "missing"
    """The person has no session token: sign in."""
    anonymous = "anonymous"
    """mdrag resolved the credential to no user."""
    expired = "expired"
    """The token ran out before it could be refreshed: sign in again."""
    refresh_expired = "refresh_expired"
    """mdrag closed the token's refresh window: sign in again."""
    refused = "refused"
    """mdrag refused the credential or the token for another reason."""


class DelegationRefusedError(Exception):
    """A turn or sign-in was refused for want of a usable delegated token (a 401 over HTTP)."""

    def __init__(self, reason: DelegationRefusal) -> None:
        super().__init__(f"delegated token refused: {reason.value}")
        self.reason = reason


class DelegationUnavailableError(Exception):
    """mdrag could not be reached in time: not a verdict on the token (a 503 over HTTP)."""


@runtime_checkable
class DelegatedTokenSource(Protocol):
    """One session's token, as a turn takes it."""

    async def token(self) -> SecretStr:
        """A token with time left, refreshed first when it is near its end. Raises `DelegationRefusedError` when
        the session can no longer act, and `DelegationUnavailableError` when mdrag cannot be asked."""
        ...


@runtime_checkable
class DelegationSessions(Protocol):
    """The sessions of an app's signed-in people, by user id."""

    def session_for(self, user_id: str) -> DelegatedTokenSource:
        """The person's session, or `DelegationRefusedError(missing)`."""
        ...
