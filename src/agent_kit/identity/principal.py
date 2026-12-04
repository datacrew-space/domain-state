"""From an identity to a request's principal, and the authorizer that keeps tenants apart."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Collection

from fastapi import Depends, HTTPException
from fastapi.concurrency import run_in_threadpool
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from agent_kit.identity.port import IdentityProvider, IdentityRejectedError, IdentityUnavailableError
from domain_state.ports import AggregateMeta
from domain_state.types import ActorKind, Principal

logger = logging.getLogger(__name__)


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
    refused.

    `read_only_roles` names roles that read their scope but never write (a viewer): `can_write` is False for them."""

    def __init__(self, *, read_only_roles: Collection[str] = ()) -> None:
        self._read_only_roles = frozenset(read_only_roles)

    async def can_read(self, principal: Principal, meta: AggregateMeta) -> bool:
        if principal.actor_kind is ActorKind.system or principal.agent_run_id is not None:
            return True
        return isinstance(principal, ScopedPrincipal) and meta.scope_id is not None and meta.scope_id == principal.scope

    async def can_write(self, principal: Principal, meta: AggregateMeta) -> bool:
        if principal.role in self._read_only_roles:
            return False
        return await self.can_read(principal, meta)


_bearer = HTTPBearer(auto_error=False, description="A token from the configured identity provider")
_credentials = Depends(_bearer)


def principal_dependency(
    provider: IdentityProvider, *, person_role: str, agent_role: str, viewer_role: str | None = None
) -> Callable[..., Awaitable[ScopedPrincipal]]:
    """The FastAPI dependency domain-state wants: bearer token in, `Principal` out. Declared with `HTTPBearer` so
    the OpenAPI description states how callers authenticate. The app names the roles its domain gives a person and
    an agent credential, and optionally `viewer_role` for a read-only identity (pair it with
    `ScopeAuthorizer(read_only_roles=...)`); a viewer token is refused with 403 when no `viewer_role` is named,
    never promoted to the person's role. The tenancy is the identity's scope."""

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
        if identity.viewer and viewer_role is None:
            raise HTTPException(status_code=403, detail="read-only tokens are not accepted here")
        if identity.viewer:
            role = viewer_role
        else:
            role = agent_role if identity.agent else person_role
        return ScopedPrincipal(
            scope=identity.scope,
            actor_id=identity.actor_id,
            actor_kind=ActorKind.agent if identity.agent else ActorKind.human,
            role=role,
            ai_assisted=identity.agent,
        )

    return resolve
