"""The browser sign-in port: what a provider implements, and the error for settings that cannot build one.

A bearer token still proves who calls (`agent_kit.identity`). A browser sign-in provider only adds a second way for a
person's own browser to prove it: a session cookie this app sets after the provider has verified the person with an
issuer. The provider decides how the person is verified; everything else here is the same whichever issuer it is.
Providers are entry points of the group `agent_kit.signin` and `APP_SIGNIN` names one.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Sequence

from fastapi import APIRouter, Request

from agent_kit.identity import Identity, IdentityConfigError
from domain_state.ports import Store


class SignInConfigError(IdentityConfigError):
    """`APP_SIGNIN` or the provider's settings cannot build a provider. `problems` lists every setting at fault, by
    name; none carries a setting's value."""

    def __init__(self, *problems: str) -> None:
        super().__init__("; ".join(problems))
        self.problems: Sequence[str] = problems


class BrowserSignIn(ABC):
    """The browser sign-in port. A provider implements these three and may add a deployment check."""

    @abstractmethod
    def session_identity(self, request: Request) -> Identity | None:
        """The person this request's own session cookie proves, or None (no cookie, or one that does not verify)."""

    @abstractmethod
    def allows_cookie_write(self, request: Request) -> bool:
        """Whether a write (POST, PUT, PATCH, DELETE) that rests on the cookie may go ahead: it must come from this
        site's own pages."""

    @abstractmethod
    def routes(self, store: Store, *, on_refusal: Callable[[str], Awaitable[None]] | None = None) -> APIRouter:
        """The sign-in routes: start, the issuer's return, sign out, and the session description the page reads.
        `store` holds the records that make a handoff single use.

        `on_refusal`, when given, is awaited once for each sign-in the return route refuses, with a short reason code
        (for example "state" or "replay") so the app can log it. The reason never carries the token, an email or a
        claim value. A good sign-in does not call it."""

    def production_problems(self) -> list[str]:
        """What is wrong with this provider's settings for a real deployment (the deploy gate lists them). A provider
        may accept settings that only a development or test run uses; these are the ones a deployment must not."""
        return []
