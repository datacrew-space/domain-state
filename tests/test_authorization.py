"""Not-yours is not_found, on reads and writes (R23, D5)."""

from __future__ import annotations

import pytest

from domain_state.errors import NotFoundError
from domain_state.ports import AggregateMeta
from domain_state.service import DomainService
from domain_state.types import Principal
from examples import estimate_domain
from tests.conftest import AGENT, OWNER, VIEWER, ctx


class ScopeAuthorizer:
    """Scope `acme` is readable by everyone but writable only by the owner and the agent."""

    async def can_read(self, principal: Principal, meta: AggregateMeta) -> bool:
        return meta.scope_id == "acme"

    async def can_write(self, principal: Principal, meta: AggregateMeta) -> bool:
        return meta.scope_id == "acme" and principal.actor_id in {"u-owner", "agent-emma"}


@pytest.fixture
def service(store, clock):
    return DomainService(estimate_domain.domain, store, ScopeAuthorizer(), clock=clock)


async def test_an_aggregate_outside_the_callers_scope_does_not_exist_for_them(service):
    with pytest.raises(NotFoundError):
        await service.create("estimate", {"title": "x"}, ctx(OWNER), scope_id="other")
    mine = (await service.create("estimate", {"title": "x"}, ctx(OWNER), scope_id="acme")).aggregate_id
    assert (await service.get("estimate", mine, AGENT)).aggregate["scope_id"] == "acme"
    with pytest.raises(NotFoundError):
        await service.create_item("estimate", mine, "line_items", {"title": "t"}, ctx(VIEWER))


async def test_reads_of_hidden_aggregates_are_not_found(store, clock, service):
    hidden = DomainService(estimate_domain.domain, store, _AllowAll(), clock=clock)
    other = (await hidden.create("estimate", {"title": "x"}, ctx(OWNER), scope_id="other")).aggregate_id
    for read in (service.get, service.outline, service.history):
        with pytest.raises(NotFoundError):
            await read("estimate", other, OWNER)
    with pytest.raises(NotFoundError):
        await service.changes("estimate", other, 0, OWNER)


async def test_wrong_aggregate_type_is_not_found(service):
    mine = (await service.create("estimate", {"title": "x"}, ctx(OWNER), scope_id="acme")).aggregate_id
    with pytest.raises(NotFoundError):
        await service.get("invoice", mine, OWNER)


class _AllowAll:
    async def can_read(self, principal, meta):
        return True

    async def can_write(self, principal, meta):
        return True
