"""Who is calling: the identity port, and what the app builds on it.

The port is `IdentityProvider.authenticate(token) -> Identity`. Everything else here (the bearer dependency, the
scope authorizer, the loader) knows nothing about how a token is checked, so a provider is one small module:
`identity_local.py` (a built-in issuer for development and tests) and `identity_dcauth.py` (the optional extra).
Providers are entry points of the group `app.identity` and `APP_AUTH` names one; no module here imports a
provider or an auth library.
"""

from __future__ import annotations

import logging
import unicodedata
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from importlib.metadata import EntryPoint, entry_points

from domain_state.ports import AggregateMeta
from domain_state.types import ActorKind, Principal
from fastapi import APIRouter, Depends, HTTPException
from fastapi.concurrency import run_in_threadpool
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.domain import AGENT, OWNER
from app.settings import Settings

logger = logging.getLogger(__name__)

ENTRY_POINT_GROUP = "app.identity"
NO_PROVIDER_MESSAGE = (
    "APP_AUTH is not set: choose an identity provider. `local` is a development issuer that signs in anyone on this "
    "machine and must not face other users; a deployment sets APP_AUTH to a provider that verifies a real issuer "
    "(see the README, Identity)"
)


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


class IdentityRejectedError(Exception):
    """The token failed verification: a 401."""


def require_stable_id(value: object) -> str:
    """`value` if it can serve as an immutable id, else `IdentityRejectedError`. Blank, not text, or email-like
    (an `@` after NFKC normalisation, so a fullwidth or small-form `@` counts) is refused: an address can be
    reassigned to someone else, and whoever holds it next would then inherit the earlier holder's records."""
    if not isinstance(value, str) or not value.strip():
        raise IdentityRejectedError("token has no usable user id")
    if "@" in unicodedata.normalize("NFKC", value):
        raise IdentityRejectedError("a user id may not be an email address")
    return value


class IdentityUnavailableError(Exception):
    """The provider could not decide (its key set could not be fetched): a 503, not a verdict on the token."""


class IdentityConfigError(ValueError):
    """`APP_AUTH` or the provider's settings cannot build a provider. Never carries a setting's value."""


class IdentityProvider(ABC):
    """The identity port. Blocking is allowed: the dependency runs it off the event loop."""

    @abstractmethod
    def authenticate(self, token: str) -> Identity:
        """The identity `token` proves, or `IdentityRejectedError` / `IdentityUnavailableError`."""

    def routes(self) -> APIRouter | None:
        """Extra routes the provider needs (the local issuer's token route), or None."""
        return None


ProviderBuilder = Callable[[Settings], IdentityProvider]


def available_providers() -> dict[str, EntryPoint]:
    return {entry.name: entry for entry in entry_points(group=ENTRY_POINT_GROUP)}


def load_identity(settings: Settings) -> IdentityProvider:
    """Build the provider `settings.auth` names. An unknown name, or a provider whose extra is not installed, is
    an `IdentityConfigError` that says what to do."""
    providers = available_providers()
    if not settings.auth:
        raise IdentityConfigError(NO_PROVIDER_MESSAGE)
    if settings.auth not in providers:
        raise IdentityConfigError(f"no identity provider named {settings.auth!r}; installed: {sorted(providers)}")
    try:
        build: ProviderBuilder = providers[settings.auth].load()
    except ImportError as err:
        raise IdentityConfigError(
            f"the identity provider {settings.auth!r} needs a package that is not installed ({err.name}); "
            f"install the extra of the same name, or set APP_AUTH to one of {sorted(providers)}"
        ) from err
    return build(settings)


def scope_for(identity: Identity) -> str:
    """The scope an identity acts in. This and `role_for` are where the app decides tenancy and roles."""
    return identity.scope


def role_for(identity: Identity) -> str:
    return AGENT if identity.agent else OWNER


class ScopedPrincipal(Principal):
    """The `Principal` of one authenticated request, carrying the scope that request's token proved. The scope
    travels with the principal the framework hands to the authorizer, so no shared state (keyed by actor, or by
    anything else) decides authorization: two requests of one subject holding tokens for different tenants each
    see their own."""

    scope: str


class ScopeAuthorizer:
    """An aggregate belongs to one scope; a caller sees and writes only aggregates of its own (anything else is a
    404). Two principals skip the scope check because the app itself built them: the runner's system principal,
    and the agent of a running turn (`agent_run_id` is set only from a verified turn credential, which is bound to
    one aggregate the starting person could already write). Any other principal that does not carry a scope is
    refused."""

    async def can_read(self, principal: Principal, meta: AggregateMeta) -> bool:
        if principal.actor_kind is ActorKind.system or principal.agent_run_id is not None:
            return True
        return isinstance(principal, ScopedPrincipal) and meta.scope_id is not None and meta.scope_id == principal.scope

    async def can_write(self, principal: Principal, meta: AggregateMeta) -> bool:
        return await self.can_read(principal, meta)


_bearer = HTTPBearer(auto_error=False, description="A token from the configured identity provider")
_credentials = Depends(_bearer)


def principal_dependency(provider: IdentityProvider):
    """The FastAPI dependency domain-state wants: bearer token in, `Principal` out. Declared with `HTTPBearer` so
    the OpenAPI description states how callers authenticate. The principal it returns is a `ScopedPrincipal`."""

    async def resolve(credentials: HTTPAuthorizationCredentials | None = _credentials) -> ScopedPrincipal:
        if credentials is None or not credentials.credentials:
            raise HTTPException(status_code=401, detail="missing bearer token", headers={"WWW-Authenticate": "Bearer"})
        try:
            identity = await run_in_threadpool(provider.authenticate, credentials.credentials)
        except IdentityRejectedError as err:
            raise HTTPException(
                status_code=401, detail="invalid or unauthorised token", headers={"WWW-Authenticate": "Bearer"}
            ) from err
        except IdentityUnavailableError as err:
            logger.warning("identity provider unavailable")
            raise HTTPException(status_code=503, detail="sign-in is unavailable") from err
        return ScopedPrincipal(
            scope=scope_for(identity),
            actor_id=identity.actor_id,
            actor_kind=ActorKind.agent if identity.agent else ActorKind.human,
            role=role_for(identity),
            ai_assisted=identity.agent,
        )

    return resolve


def whoami(identity_scope: Mapping[str, str]) -> dict[str, str]:
    """The body of `GET /me`."""
    return dict(identity_scope)
