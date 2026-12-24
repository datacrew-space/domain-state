"""Grants: an agent steers a record only through a grant on that record, and starts one for a person only with that
person's token (app-baseline ADR 0001, addendum of 2026-12-23).

Nothing here knows which app it is in. An app takes the module as it is and supplies:

* a `grants: list[Grant]` collection on its aggregate, registered with `register_grants`;
* `GrantAuthorizer`, with the app's ceiling (what the record's owner may do with it now) and its choice of whether a
  matching scope still admits an agent;
* `GrantCreationPolicy`, for domain-state's `creation_policy` port;
* a `PersonVerifier` over its identity provider, with `OwnerTokenMiddleware` and `document_owner_header`;
* a principal dependency that returns a `GrantPrincipal` and runs `verified_owner` on a second credential;
* a store that implements `GrantSearch`, for `mount_grant_routes`.

The record has one owner, the person it is for, and any number of editors. A grantee is a kind, an id and a role.
The only kind written today is `agent` (by its immutable `actor_id`) and the only role is `editor`. A role that asks
but cannot decide is reserved: it is added to the role and left out of `DECIDING_ROLES`.

See `docs/agent-kit/contract.md` section 13 for the wiring.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Literal, Protocol, runtime_checkable

from fastapi import APIRouter, Depends, FastAPI
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator
from starlette.types import ASGIApp, Receive, Scope, Send

from agent_kit.tools import AppToolSurface
from domain_state.definition import AggregateType
from domain_state.errors import DomainError, FieldNotWritableError, GuardFailedError, ValidationFailedError
from domain_state.fastapi.errors import envelope_response
from domain_state.model import Item
from domain_state.ops import OpContext
from domain_state.ports import AggregateMeta, Creation, Store
from domain_state.service import DomainService
from domain_state.types import ActorKind, Concurrency, Principal

__all__ = [
    "AGENT_KIND",
    "COLLECTION",
    "DECIDING_ROLES",
    "EDITOR",
    "OWNER_HEADER",
    "OWNER_ROLE",
    "OWNER_STATE_KEY",
    "RETRIES",
    "Access",
    "AgentArgs",
    "Ceiling",
    "Grant",
    "GrantAuthorizer",
    "GrantCreationPolicy",
    "GrantPrincipal",
    "GrantSearch",
    "Granted",
    "GrantedList",
    "GrantlessToolSurface",
    "Grants",
    "GrantsOf",
    "OwnerTokenMiddleware",
    "OwnerTokenRefusedError",
    "Person",
    "PersonVerifier",
    "Removal",
    "RemovalFailed",
    "RemoveArgs",
    "document_owner_header",
    "home_scope",
    "kept_grant",
    "mount_grant_routes",
    "register_grants",
    "stored_grants",
    "verified_owner",
]

COLLECTION = "grants"
AGENT_KIND = "agent"
EDITOR = "editor"
DECIDING_ROLES = frozenset({EDITOR})
"""The grant roles that may write. A grant with any other known role reads only."""
OWNER_ROLE = "owner"
"""The role of the person who manages access (domain-state's default owner role)."""

OWNER_HEADER = "X-Owner-Token"
"""The second credential of a start on a person's behalf: that person's own token, bare (no `Bearer`)."""
OWNER_STATE_KEY = "owner_token"


def _agent_id(value: str) -> str:
    if not value.strip() or value != value.strip():
        raise ValueError("an agent is named by its id, with no blanks around it")
    if "@" in unicodedata.normalize("NFKC", value):
        raise ValueError("an agent is named by its immutable id, never by an email address")
    return value


class Grant(Item):
    """Who besides the owner may steer this record. Only the owner gives one or takes it away."""

    title_field = "grantee_id"

    kind: Literal["agent"]
    grantee_id: str = Field(min_length=1, max_length=200)
    role: Literal["editor"] = EDITOR

    @field_validator("grantee_id")
    @classmethod
    def _an_id(cls, value: str) -> str:
        return _agent_id(value)


class GrantPrincipal(Principal):
    """The principal of one authenticated request, as the grant rule needs it."""

    scope: str
    """The tenancy the request's token proved."""
    person_id: str | None = None
    """The verified id of the person an agent is starting a record for; set only on the call that creates it."""


def home_scope(principal: GrantPrincipal) -> str:
    """The scope a principal's own records belong in. An agent's is its own id, whatever tenancy its token names: a
    shared tenancy would let it file a record among a person's."""
    return principal.actor_id if principal.actor_kind is ActorKind.agent else principal.scope


def kept_grant(grants: Iterable[dict[str, Any]], agent_id: str) -> dict[str, Any] | None:
    return next(
        (g for g in grants if g["kind"] == AGENT_KIND and g["grantee_id"] == agent_id and g["verdict"] == "kept"),
        None,
    )


# --- the rule ------------------------------------------------------------------------------------------------


class Access(StrEnum):
    none = "none"
    read = "read"
    write = "write"


GrantsOf = Callable[[AggregateMeta], Awaitable[Sequence[dict[str, Any]]]]
Ceiling = Callable[[AggregateMeta], Awaitable[Access]]


def stored_grants(store: Store) -> GrantsOf:
    async def grants_of(meta: AggregateMeta) -> Sequence[dict[str, Any]]:
        stored = await store.load(meta.id) if meta.id is not None else None
        return stored.state.get(COLLECTION, []) if stored is not None and stored.type == meta.type else []

    return grants_of


class GrantAuthorizer:
    """A person reads and writes the records of their own scope. An agent reaches a record only through a kept grant
    on it, and never further than `ceiling` says the owner may go now. Anything else is a 404.

    Two principals skip the check because the app itself built them: the system principal, and the agent of a running
    turn (`agent_run_id` comes only from a turn credential, which is bound to one record). That turn finishes even if
    the agent that started it has since lost its grant: it does not act as that agent."""

    def __init__(
        self,
        *,
        grants_of: GrantsOf,
        ceiling: Ceiling,
        scope_admits_agents: bool,
        read_only_roles: Iterable[str] = (),
    ) -> None:
        self._grants_of = grants_of
        self._ceiling = ceiling
        self._scope_admits_agents = scope_admits_agents
        self._read_only = frozenset(read_only_roles)

    async def can_read(self, principal: Principal, meta: AggregateMeta) -> bool:
        return await self._access(principal, meta) is not Access.none

    async def can_write(self, principal: Principal, meta: AggregateMeta) -> bool:
        return principal.role not in self._read_only and await self._access(principal, meta) is Access.write

    async def _access(self, principal: Principal, meta: AggregateMeta) -> Access:
        if principal.actor_kind is ActorKind.system or principal.agent_run_id is not None:
            return Access.write
        if not isinstance(principal, GrantPrincipal):
            return Access.none
        in_scope = meta.scope_id is not None and meta.scope_id == principal.scope
        if principal.actor_kind is ActorKind.human:
            return Access.write if in_scope else Access.none
        if meta.id is None:
            # A create, and a replayed one, which is authorized before the creation policy is asked: the person's
            # token has to be there both times for the person's scope to be open.
            owner = principal.person_id or principal.actor_id
            admitted = meta.scope_id == owner or (self._scope_admits_agents and in_scope)
            return Access.write if admitted else Access.none
        level = Access.write
        if not (self._scope_admits_agents and in_scope):
            grant = kept_grant(await self._grants_of(meta), principal.actor_id)
            if grant is None:
                return Access.none
            level = Access.write if grant["role"] in DECIDING_ROLES else Access.read
        ceiling = await self._ceiling(meta)
        if Access.none in (level, ceiling):
            return Access.none
        return Access.write if level is ceiling is Access.write else Access.read


class GrantCreationPolicy:
    """domain-state's `CreationPolicy`: what an agent creates belongs to the person whose token it presented, or to
    itself, and it gets an editor grant on it in the same commit. A person's own create and a running turn's are left
    as they are."""

    async def for_create(self, principal: Principal, type_name: str, scope_id: str | None) -> Creation | None:
        if not isinstance(principal, GrantPrincipal) or principal.actor_kind is not ActorKind.agent:
            return None
        if principal.agent_run_id is not None:
            return None
        grant = {"kind": AGENT_KIND, "grantee_id": principal.actor_id, "role": EDITOR}
        return Creation(owner_id=principal.person_id or principal.actor_id, items={COLLECTION: [grant]})


# --- the collection, its verbs and its guards ----------------------------------------------------------------


class AgentArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent_id: str = Field(min_length=1, max_length=200)

    @field_validator("agent_id")
    @classmethod
    def _an_id(cls, value: str) -> str:
        return _agent_id(value)


def _manages_access(principal: Principal) -> bool:
    return principal.actor_kind is ActorKind.human and principal.agent_run_id is None and principal.role == OWNER_ROLE


def register_grants(aggregate: AggregateType) -> None:
    """Add the verbs and guards of the `grants` collection (a `list[Grant]` field of the aggregate)."""

    @aggregate.verb("grant_agent", args=AgentArgs, roles=[OWNER_ROLE], concurrency=Concurrency.commutative)
    def grant_agent(draft: Any, args: AgentArgs) -> None:
        """Let an agent steer this record. It may answer and decide; it cannot delete or change who has access."""
        held = [g.model_dump() for g in draft.aggregate.grants]
        if kept_grant(held, args.agent_id) is None:
            draft.create(COLLECTION, {"kind": AGENT_KIND, "grantee_id": args.agent_id, "role": EDITOR})

    @aggregate.verb("remove_agent", args=AgentArgs, roles=[OWNER_ROLE], concurrency=Concurrency.commutative)
    def remove_agent(draft: Any, args: AgentArgs) -> None:
        """Take an agent's access to this record away, from its next call on."""
        for grant in list(draft.aggregate.grants):
            if grant.grantee_id == args.agent_id and grant.verdict == "kept":
                draft.set_verdict("dismissed", collection=COLLECTION, item_id=grant.id)

    @aggregate.guard("only_the_owner_changes_who_has_access", applies_to=COLLECTION)
    def only_the_owner_changes_who_has_access(ctx: Any, before: Grant | None, after: Grant | None) -> None:
        """Every way of writing a grant ends here: a verb, a generic item route, a batch. The one exception is the
        grant the server itself writes when an agent creates a record."""
        if after is not None and after.id in ctx.server_item_ids:
            return
        if not _manages_access(ctx.principal):
            raise FieldNotWritableError("only the owner gives, changes or removes access")
        if before is not None and after is not None:
            if (before.kind, before.grantee_id) != (after.kind, after.grantee_id):
                raise GuardFailedError("a grant names one grantee for good: remove it and give another")

    @aggregate.guard("one_grant_for_each_grantee", applies_to="aggregate")
    def one_grant_for_each_grantee(ctx: Any, before: Any, after: Any) -> None:
        kept = [(g.kind, g.grantee_id) for g in after.grants if g.verdict == "kept"]
        if len(kept) != len(set(kept)):
            raise GuardFailedError("this agent already has access")


class GrantlessToolSurface(AppToolSurface):
    """The tools of the app's own agent, without any that writes a grant: it never gives, widens or restores access,
    and is not offered a tool that would only be refused."""

    def bind(self, app: FastAPI) -> None:
        super().bind(app)
        for tools in self._tools.values():
            for name in [n for n, tool in tools.items() if tool.write and f"/{COLLECTION}" in tool.path]:
                del tools[name]


# --- the person's token --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Person:
    """What the second credential proved."""

    actor_id: str
    scope: str
    read_only: bool


class OwnerTokenRefusedError(Exception):
    """The second credential does not prove a person who may own the record. The message never holds the token."""


PersonVerifier = Callable[[str], Awaitable[Person]]
"""Verify a token with the app's identity provider; raises `OwnerTokenRefusedError` for one that does not verify."""


async def verified_owner(verify: PersonVerifier, token: SecretStr, agent_id: str) -> str:
    """The id of the person `token` proves, who will own what the agent `agent_id` creates."""
    person = await verify(token.get_secret_value())
    if person.read_only:
        raise OwnerTokenRefusedError("that token can only read, so it cannot start anything")
    if person.actor_id == agent_id:
        raise OwnerTokenRefusedError("that token names the calling agent, not another person")
    if person.scope != person.actor_id:
        raise OwnerTokenRefusedError("that person's records are not filed under their own id, so none can be made")
    return person.actor_id


class OwnerTokenMiddleware:
    """Take the second credential out of the request before anything else sees it. It is kept, as a `SecretStr`, only
    for the one call that creates a record; on any other call, or with no `Authorization` header (a browser's cookie),
    or twice, the request is refused. Add it last, so that it is the outermost layer."""

    def __init__(self, app: ASGIApp, *, create_path: str) -> None:
        self.app = app
        self._create_path = create_path

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        name = OWNER_HEADER.lower().encode()
        values = [value for key, value in scope["headers"] if key.lower() == name]
        if not values:
            await self.app(scope, receive, send)
            return
        # In place: an outer layer that holds this scope must not find the header in it either.
        scope["headers"] = [(key, value) for key, value in scope["headers"] if key.lower() != name]
        path = scope["path"].removeprefix(scope.get("root_path", ""))
        authorized = any(key.lower() == b"authorization" for key, _ in scope["headers"])
        if len(values) != 1 or scope["method"] != "POST" or path != self._create_path or not authorized:
            message = f"{OWNER_HEADER} is accepted only from an agent creating a record for a person"
            await envelope_response(ValidationFailedError(message, field=OWNER_HEADER))(scope, receive, send)
            return
        scope.setdefault("state", {})[OWNER_STATE_KEY] = SecretStr(values[0].decode("latin-1"))
        await self.app(scope, receive, send)


def document_owner_header(app: FastAPI, create_path: str) -> None:
    """Describe the header on the create operation, and on no other, in the app's OpenAPI description."""
    describe = app.openapi
    parameter = {
        "name": OWNER_HEADER,
        "in": "header",
        "required": False,
        "schema": {"type": "string"},
        "description": (
            "An agent starting a record for a person sends that person's own token here, bare, next to its own "
            "credential in Authorization. The person becomes the owner and the agent an editor. It is used for this "
            "one call and never stored. scope_id must be that person's user id. Without it the agent creates a record "
            "of its own, and scope_id must be the agent's own id."
        ),
    }

    def openapi() -> dict[str, Any]:
        schema = describe()
        parameters = schema["paths"][create_path]["post"].setdefault("parameters", [])
        if parameter not in parameters:
            parameters.append(parameter)
        return schema

    app.openapi = openapi


# --- lists, and removing an agent everywhere -----------------------------------------------------------------


@runtime_checkable
class GrantSearch(Protocol):
    """A store that can say which records have ever granted an id. Its answer is a list of candidates: every caller
    reads the grants themselves."""

    async def records_granting(self, type_name: str, grantee_id: str) -> list[str]: ...


class RemoveArgs(AgentArgs):
    op_id: str = Field(min_length=1, max_length=200)
    """New for each removal; send the same one again only to retry that removal."""


class Removal(BaseModel):
    agent_id: str
    removed: list[str]
    """The records whose grant was removed."""
    failed: list[str]
    """The records that still grant the agent; send the request again."""


class Granted(BaseModel):
    id: str
    summary: dict[str, Any]


class GrantedList(BaseModel):
    items: list[Granted]


RETRIES = 3

RemovalFailed = Callable[[str, str], Awaitable[None]]
"""Told of a grant that was not removed, by record id and error code: the app logs it with its own logger."""


class Grants:
    """Reads and removals across records."""

    def __init__(
        self, service: DomainService, search: GrantSearch, type_name: str, *, on_removal_failed: RemovalFailed
    ) -> None:
        self._service = service
        self._search = search
        self._type = type_name
        self._on_removal_failed = on_removal_failed

    async def _records(self, agent_id: str) -> list[tuple[str, AggregateMeta, dict[str, Any]]]:
        found = []
        for record_id in sorted(await self._search.records_granting(self._type, agent_id)):
            stored = await self._service.store.load(record_id)
            if stored is None or stored.type != self._type:
                continue
            if kept_grant(stored.state.get(COLLECTION, []), agent_id) is not None:
                meta = AggregateMeta(type=self._type, id=record_id, scope_id=stored.scope_id)
                found.append((record_id, meta, stored.state))
        return found

    async def granted_to(self, principal: Principal) -> list[tuple[str, dict[str, Any]]]:
        """The records `principal` was granted and can read now, with their state."""
        return [
            (record_id, state)
            for record_id, meta, state in await self._records(principal.actor_id)
            if await self._service.authorizer.can_read(principal, meta)
        ]

    async def remove_everywhere(self, agent_id: str, principal: Principal, op_id: str) -> Removal:
        """Remove `agent_id` from every record the person can write. Safe to run again."""
        removal = Removal(agent_id=agent_id, removed=[], failed=[])
        for record_id, meta, _ in await self._records(agent_id):
            if not await self._service.authorizer.can_write(principal, meta):
                continue
            (
                removal.removed
                if await self._remove(record_id, agent_id, principal, f"{op_id}:{record_id}")
                else removal.failed
            ).append(record_id)
        return removal

    async def _remove(self, record_id: str, agent_id: str, principal: Principal, op_id: str) -> bool:
        ctx = OpContext(principal=principal, op_id=op_id)
        for attempt in range(1, RETRIES + 1):
            try:
                await self._service.call_verb(self._type, record_id, "remove_agent", ctx, args={"agent_id": agent_id})
            except DomainError as err:
                if not err.retryable or attempt == RETRIES:
                    await self._on_removal_failed(record_id, err.code.value)
                    return False
            else:
                return True
        return False


def mount_grant_routes(
    app: FastAPI,
    grants: Grants,
    principal_dependency: Callable[..., Any],
    *,
    path: str,
    summarize: Callable[[dict[str, Any]], BaseModel],
) -> None:
    """Add `GET /granted-{path}` (what the caller was granted) and `POST /agent-grants/remove` (the person takes an
    agent off all their records)."""
    router = APIRouter(tags=["grants"])
    current = Depends(principal_dependency)

    @router.get(
        f"/granted-{path}",
        operation_id=f"granted_{path.replace('-', '_')}",
        summary="The records the caller has been granted and can read now",
        response_model=GrantedList,
    )
    async def granted(principal: Principal = current) -> GrantedList:
        rows = await grants.granted_to(principal)
        return GrantedList(items=[Granted(id=i, summary=summarize(state).model_dump()) for i, state in rows])

    @router.post(
        "/agent-grants/remove",
        operation_id="remove_agent_everywhere",
        summary="Remove an agent from every record of the caller's",
        response_model=Removal,
    )
    async def remove(body: RemoveArgs, principal: Principal = current) -> Removal:
        if not _manages_access(principal):
            raise FieldNotWritableError("only the person changes who has access to their records")
        return await grants.remove_everywhere(body.agent_id, principal, body.op_id)

    app.include_router(router)
