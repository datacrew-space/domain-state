"""The identity port: what a verified token says, the errors a provider raises, and the id rules every provider shares.

A provider is `IdentityProvider.authenticate(token) -> Identity`. Nothing outside a provider knows how a token is
checked: token verification and key-set handling belong to crew-auth, and a provider here only maps what crew-auth
verified onto an `Identity`.
"""

from __future__ import annotations

import unicodedata
from abc import ABC, abstractmethod
from dataclasses import dataclass

from fastapi import APIRouter


@dataclass(frozen=True)
class Identity:
    """What a verified token says about its holder."""

    actor_id: str
    """The principal's immutable user id, never an email address (it is what writes are attributed to)."""
    scope: str
    """The tenancy: a person and the agent credentials made for them share one scope and see the same records.
    It derives from an immutable id (by default the user id itself), never from an email, which can be reassigned."""
    agent: bool = False
    """True for a service or agent credential, false for a person."""
    viewer: bool = False
    """True when the token grants read access only. The app maps it to a read-only role of its own."""


class IdentityRejectedError(Exception):
    """The token failed verification: a 401."""


class IdentityUnavailableError(Exception):
    """The provider could not decide (its key set could not be fetched): a 503, not a verdict on the token."""


class IdentityConfigError(ValueError):
    """`APP_AUTH` or the provider's settings cannot build a provider. Never carries a setting's value."""


def require_stable_id(value: object) -> str:
    """`value` if it can serve as an immutable id, else `IdentityRejectedError`. Blank, not text, or email-like
    (an `@` after NFKC normalisation, so a fullwidth or small-form `@` counts) is refused: an address can be
    reassigned to someone else, and whoever holds it next would then inherit the earlier holder's records."""
    if not isinstance(value, str) or not value.strip():
        raise IdentityRejectedError("token has no usable user id")
    if "@" in unicodedata.normalize("NFKC", value):
        raise IdentityRejectedError("a user id may not be an email address")
    return value


class IdentityProvider(ABC):
    """The identity port. Blocking is allowed: the dependency runs it off the event loop."""

    @abstractmethod
    def authenticate(self, token: str) -> Identity:
        """The identity `token` proves, or `IdentityRejectedError` / `IdentityUnavailableError`."""

    def routes(self) -> APIRouter | None:
        """Extra routes the provider needs (the local issuer's token route), or None."""
        return None
