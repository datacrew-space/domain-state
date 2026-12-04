"""The request dependency for an app that takes both a bearer token and a signed-in browser's cookie.

The bearer path is `agent_kit.identity.principal_dependency`, unchanged (so wrapping the provider, as
`accepting_delegated_tokens` does, still applies). The cookie speaks for the person only when the request carries no
`Authorization` header at all: a bad bearer token never falls back to the cookie, and a bearer token for someone else
is that someone else whatever the cookie says. A write that rests on the cookie must come from this site's own pages
(`BrowserSignIn.allows_cookie_write`), since a browser sends a cookie on a cross-site request too.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from agent_kit.identity import IdentityProvider, ScopedPrincipal, principal_dependency
from agent_kit.signin.port import BrowserSignIn
from domain_state.types import ActorKind

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

_bearer = HTTPBearer(auto_error=False, description="A token from the configured identity provider")
_credentials = Depends(_bearer)


def cookie_principal_dependency(
    provider: IdentityProvider,
    signin: BrowserSignIn,
    *,
    person_role: str,
    agent_role: str,
    viewer_role: str | None = None,
) -> Callable[..., Awaitable[ScopedPrincipal]]:
    """The FastAPI dependency domain-state wants: a bearer token or the sign-in cookie in, `Principal` out. A person
    signed in by cookie is the app's `person_role` with their own scope, the same as by bearer token. A cookie never
    carries the viewer role (DataCrew sign-in never sets it); `viewer_role` only goes to the bearer path."""
    bearer = principal_dependency(provider, person_role=person_role, agent_role=agent_role, viewer_role=viewer_role)

    async def resolve(request: Request, credentials: HTTPAuthorizationCredentials | None = _credentials):
        if request.headers.get("authorization") is not None:
            return await bearer(credentials)
        identity = signin.session_identity(request)
        if identity is None:
            raise HTTPException(status_code=401, detail="not signed in", headers={"WWW-Authenticate": "Bearer"})
        if request.method not in SAFE_METHODS and not signin.allows_cookie_write(request):
            raise HTTPException(status_code=403, detail="a write made with the session cookie must come from this site")
        return ScopedPrincipal(
            scope=identity.scope,
            actor_id=identity.actor_id,
            actor_kind=ActorKind.agent if identity.agent else ActorKind.human,
            role=agent_role if identity.agent else person_role,
            ai_assisted=identity.agent,
        )

    return resolve
