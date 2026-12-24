"""An example app over `agent_kit.grants`: a `page` with notes, wired the way the contract (section 13) says. What is
written here is what an app supplies; the rule is the module's."""

from __future__ import annotations

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field

from agent_kit.grants import (
    OWNER_HEADER,
    OWNER_STATE_KEY,
    Access,
    Grant,
    GrantAuthorizer,
    GrantCreationPolicy,
    GrantPrincipal,
    Grants,
    OwnerTokenMiddleware,
    OwnerTokenRefusedError,
    Person,
    document_owner_header,
    mount_grant_routes,
    register_grants,
    stored_grants,
    verified_owner,
)
from agent_kit.identity import IdentityProvider, IdentityRejectedError
from domain_state.definition import Domain
from domain_state.errors import FieldNotWritableError, ValidationFailedError
from domain_state.fastapi.app import create_app
from domain_state.model import Aggregate, Item
from domain_state.ports import AggregateMeta
from domain_state.service import DomainService
from domain_state.stores.memory import InMemoryStore
from domain_state.types import ActorKind

OWNER = "owner"
VIEWER = "viewer"
CALLER = "agent:caller"
AUTHOR = "agent:author"
CREATE_PATH = "/pages"

domain = Domain("pages", roles=[OWNER, VIEWER, CALLER, AUTHOR])


class Note(Item):
    title: str


class Page(Aggregate):
    title: str
    notes: list[Note] = Field(default_factory=list)
    grants: list[Grant] = Field(default_factory=list)


pages = domain.aggregate(Page, name="page", path="pages")
pages.listable()
register_grants(pages)


class PageSummary(BaseModel):
    title: str


class Store(InMemoryStore):
    """The one query the app owns."""

    async def records_granting(self, type_name: str, grantee_id: str) -> list[str]:
        return [
            record_id
            for record_id, stored in self._aggregates.items()
            if stored.type == type_name and any(g["grantee_id"] == grantee_id for g in stored.state.get("grants", []))
        ]


def build_app(provider: IdentityProvider) -> tuple[FastAPI, list[tuple[str, str]]]:
    """The app, and the grants it failed to remove."""

    async def ceiling(meta: AggregateMeta) -> Access:
        return Access.write

    async def verify(token: str) -> Person:
        try:
            identity = await run_in_threadpool(provider.authenticate, token)
        except IdentityRejectedError as err:
            raise OwnerTokenRefusedError("the person's token is invalid or has expired") from err
        return Person(actor_id=identity.actor_id, scope=identity.scope, read_only=identity.viewer)

    async def resolve(
        request: Request, bearer: HTTPAuthorizationCredentials | None = Depends(HTTPBearer(auto_error=False))
    ) -> GrantPrincipal:
        if bearer is None:
            raise HTTPException(status_code=401, detail="missing bearer token")
        try:
            identity = await run_in_threadpool(provider.authenticate, bearer.credentials)
        except IdentityRejectedError as err:
            raise HTTPException(status_code=401, detail="invalid token") from err
        principal = GrantPrincipal(
            actor_id=identity.actor_id,
            actor_kind=ActorKind.agent if identity.agent else ActorKind.human,
            role=CALLER if identity.agent else VIEWER if identity.viewer else OWNER,
            ai_assisted=identity.agent,
            scope=identity.scope,
        )
        token = getattr(request.state, OWNER_STATE_KEY, None)
        if token is None:
            return principal
        if principal.actor_kind is not ActorKind.agent:
            raise ValidationFailedError("only an agent starts a record with a person's token", field=OWNER_HEADER)
        try:
            person_id = await verified_owner(verify, token, principal.actor_id)
        except OwnerTokenRefusedError as err:
            raise FieldNotWritableError(str(err), field=OWNER_HEADER) from err
        return principal.model_copy(update={"person_id": person_id})

    store = Store()
    authorizer = GrantAuthorizer(
        grants_of=stored_grants(store), ceiling=ceiling, scope_admits_agents=False, read_only_roles=[VIEWER]
    )
    service = DomainService(domain, store, authorizer, creation_policy=GrantCreationPolicy())
    app = create_app(domain, service, resolve)
    document_owner_header(app, CREATE_PATH)
    app.add_middleware(OwnerTokenMiddleware, create_path=CREATE_PATH)

    failed: list[tuple[str, str]] = []

    async def removal_failed(record_id: str, code: str) -> None:
        failed.append((record_id, code))

    grants = Grants(service, store, "page", on_removal_failed=removal_failed)
    mount_grant_routes(app, grants, resolve, path=pages.path, summarize=lambda state: PageSummary(title=state["title"]))
    return app, failed
