"""Conforming apps for the conformance suite: a real FastAPI app per domain, with bearer-token auth and a
scope-checking Authorizer, so the suite's unauthenticated and other-scope calls mean something.

Each builder returns `(app, profile)`: the pair a domain repo hands to `run_conformance` or to
`make_conformance_tests`.
"""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI, Header, HTTPException

from domain_state.fastapi import build_router, domain_openapi, install_error_handlers
from domain_state.ports import AggregateMeta
from domain_state.service import DomainService
from domain_state.stores.memory import InMemoryStore
from domain_state.testing.conformance import ConformanceProfile
from domain_state.types import ActorKind, Principal
from examples import estimate_domain
from tests import research_domain

OWNER = Principal(actor_id="p-owner", actor_kind=ActorKind.human, role="owner")
AGENT = Principal(
    actor_id="p-agent", actor_kind=ActorKind.agent, role="agent:author", ai_assisted=True, agent_run_id="run-7"
)
DELEGATED = Principal(
    actor_id="p-agent", actor_kind=ActorKind.agent, role="agent:author", ai_assisted=True, agent_run_id="run-8",
    on_behalf_of="p-owner",
)  # fmt: skip
OTHER = Principal(actor_id="p-other", actor_kind=ActorKind.human, role="owner")
SYSTEM = Principal(actor_id="p-system", actor_kind=ActorKind.system, role="owner")
SCOPE_OF = {"p-owner": "scope-a", "p-agent": "scope-a", "p-other": "scope-b"}


class ScopeAuthorizer:
    """A principal sees and writes only aggregates of its own scope (R23: anything else is 404). The host's own
    system principal (completion hooks) acts in every scope."""

    async def can_read(self, principal: Principal, meta: AggregateMeta) -> bool:
        return principal.actor_kind is ActorKind.system or meta.scope_id == SCOPE_OF.get(principal.actor_id)

    async def can_write(self, principal: Principal, meta: AggregateMeta) -> bool:
        return await self.can_read(principal, meta)


class Identities:
    """Token -> stable principal. `rename` issues a new token for the same principal, the way an identity
    rename or an anonymous-to-real-account claim does (R21): the credential changes, the principal id does not."""

    def __init__(self) -> None:
        self.tokens: dict[str, Principal] = {
            "t-owner": OWNER, "t-agent": AGENT, "t-delegated": DELEGATED, "t-other": OTHER,
        }  # fmt: skip

    async def principal(self, authorization: str | None = Header(None)) -> Principal:
        token = (authorization or "").removeprefix("Bearer ").strip()
        if token not in self.tokens:
            raise HTTPException(status_code=401, detail="missing or unknown bearer token")
        return self.tokens[token]

    async def rename(self, actor: str) -> dict[str, str]:
        old = f"t-{actor}"
        new = f"{old}-renamed"
        self.tokens[new] = self.tokens.pop(old)
        return bearer(new)


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def make_store(kind: str | Any) -> Any:
    """A store by kind name, or `kind` itself when it is already a store (e.g. a `PostgresStore` whose lifetime
    the caller manages)."""
    if not isinstance(kind, str):
        return kind
    if kind == "memory":
        return InMemoryStore()
    from domain_state.stores.sqlite import SqliteStore

    return SqliteStore(":memory:")


def make_app(
    domain, store_kind: str | Any = "memory", identities: Identities | None = None, **service_kwargs: Any
) -> tuple[FastAPI, DomainService, Identities]:
    """`identities` swaps in a host whose credential handling is under test (e.g. one that is broken)."""
    identities = identities or Identities()
    service = DomainService(domain, make_store(store_kind), ScopeAuthorizer(), **service_kwargs)
    app = FastAPI()
    app.include_router(build_router(domain, service, identities.principal))
    install_error_handlers(app)
    domain_openapi(app, domain)
    return app, service, identities


def actors(identities: Identities) -> dict[str, Any]:
    return {
        "owner": bearer("t-owner"),
        "agent": bearer("t-agent"),
        "delegated": bearer("t-delegated"),
        "other_scope": bearer("t-other"),
    }


def estimate_setup(
    store_kind: str | Any = "memory", identities: Identities | None = None
) -> tuple[FastAPI, ConformanceProfile]:
    app, _, identities = make_app(estimate_domain.domain, store_kind, identities)
    profile = ConformanceProfile(
        actors=actors(identities),
        aggregate_path="/estimates",
        aggregate_body={"data": {"title": "Kitchen"}, "scope_id": "scope-a"},
        item_collection="line_items",
        item_body={"data": {"title": "Tile", "quantity": 2, "cost": {"material": 10, "labor": 5}}},
        guarded_field="approved_by",
        guarded_value="p-owner",
        strict_patch={"notes": "measured twice"},
        rename_identity=identities.rename,
    )
    return app, profile


def research_setup(
    store_kind: str | Any = "memory", identities: Identities | None = None
) -> tuple[FastAPI, ConformanceProfile]:
    app, _, identities = make_app(research_domain.domain, store_kind, identities)
    profile = ConformanceProfile(
        actors=actors(identities),
        aggregate_path="/projects",
        aggregate_body={"data": {"title": "Hunt"}, "scope_id": "scope-a"},
        item_collection="sections",
        item_body={"data": {"title": "Background"}},
        guarded_field="locked_by",
        guarded_value="p-owner",
        strict_patch={"body": "what we know so far"},
    )
    return app, profile
