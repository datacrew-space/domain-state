from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest

from domain_state.ops import OpContext
from domain_state.ports import AllowAllAuthorizer
from domain_state.service import DomainService
from domain_state.stores.memory import InMemoryStore
from domain_state.types import ActorKind, Principal
from examples import estimate_domain
from tests import research_domain

OWNER = Principal(actor_id="u-owner", actor_kind=ActorKind.human, role="owner")
EDITOR = Principal(actor_id="u-editor", actor_kind=ActorKind.human, role="editor")
AGENT = Principal(
    actor_id="agent-emma", actor_kind=ActorKind.agent, role="agent:author", ai_assisted=True, agent_run_id="run-1"
)
VIEWER = Principal(actor_id="u-viewer", actor_kind=ActorKind.human, role="viewer")


class FakeClock:
    def __init__(self) -> None:
        self.current = datetime(2026, 9, 26, 12, 0, tzinfo=UTC)

    def now(self) -> datetime:
        return self.current

    def advance(self, **kwargs: float) -> None:
        self.current += timedelta(**kwargs)


def ctx(principal: Principal = OWNER, **kwargs) -> OpContext:
    kwargs.setdefault("op_id", uuid.uuid4().hex)
    return OpContext(principal=principal, **kwargs)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def store() -> InMemoryStore:
    return InMemoryStore()


@pytest.fixture
def estimates(store, clock) -> DomainService:
    return DomainService(estimate_domain.domain, store, AllowAllAuthorizer(), clock=clock)


@pytest.fixture
def research(store, clock) -> DomainService:
    return DomainService(research_domain.domain, store, AllowAllAuthorizer(), clock=clock)


@pytest.fixture
async def estimate(estimates) -> str:
    result = await estimates.create("estimate", {"title": "Kitchen"}, ctx())
    return result.aggregate_id


@pytest.fixture
async def project(research) -> str:
    result = await research.create("project", {"title": "Hunt"}, ctx())
    return result.aggregate_id
