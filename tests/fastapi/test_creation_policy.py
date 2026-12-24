"""The create route with a `CreationPolicy`: the app's auth dependency verifies the agent and the person, and no part
of the body reaches the owner or the server's items."""

from __future__ import annotations

from contextvars import ContextVar

import httpx
import pytest
from fastapi import FastAPI, Header

from domain_state.errors import FieldNotWritableError
from domain_state.fastapi.errors import install_error_handlers
from domain_state.fastapi.router import build_router
from domain_state.ports import AllowAllAuthorizer, Creation
from domain_state.service import DomainService
from domain_state.stores.memory import InMemoryStore
from domain_state.types import ActorKind, Principal
from tests import grant_domain
from tests.conftest import AGENT, EDITOR, OWNER

_person: ContextVar[str | None] = ContextVar("person", default=None)
PEOPLE = {OWNER.actor_id: OWNER, EDITOR.actor_id: EDITOR}


class ForVerifiedPerson:
    async def for_create(self, principal: Principal, type_name: str, scope_id: str | None) -> Creation | None:
        if principal.actor_kind is not ActorKind.agent:
            return None
        person = _person.get()
        if person is None:
            raise FieldNotWritableError("an agent starts a session only with the person's token")
        return Creation(owner_id=person, items={"grants": [{"actor_id": principal.actor_id, "role": "editor"}]})


async def principal(x_caller: str = Header(), x_person: str | None = Header(default=None)) -> Principal:
    # Stands for token verification. It must be `async def`: a context variable set in a sync dependency is lost.
    _person.set(PEOPLE[x_person].actor_id if x_person else None)
    return PEOPLE.get(x_caller, AGENT)


@pytest.fixture
async def client():
    service = DomainService(
        grant_domain.domain, InMemoryStore(), AllowAllAuthorizer(), creation_policy=ForVerifiedPerson()
    )
    app = FastAPI()
    install_error_handlers(app)
    app.include_router(build_router(grant_domain.domain, service, principal))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
        yield http


async def rows(client: httpx.AsyncClient, caller: str) -> list[str]:
    response = await client.get("/sessions", headers={"x-caller": caller})
    assert response.status_code == 200
    return [row["id"] for row in response.json()["items"]]


FOR_OWNER = {"x-caller": AGENT.actor_id, "x-person": OWNER.actor_id}


async def test_the_person_named_by_the_verified_token_owns_the_record(client):
    created = await client.post("/sessions", json={"op_id": "1", "data": {"title": "t"}}, headers=FOR_OWNER)
    assert created.status_code == 201, created.text
    aggregate_id = created.json()["aggregate_id"]
    assert await rows(client, OWNER.actor_id) == [aggregate_id]
    assert await rows(client, EDITOR.actor_id) == []
    assert await rows(client, AGENT.actor_id) == []
    read = await client.get(f"/sessions/{aggregate_id}", headers={"x-caller": OWNER.actor_id})
    assert [g["actor_id"] for g in read.json()["aggregate"]["grants"]] == [AGENT.actor_id]


@pytest.mark.parametrize(
    ("body", "status"),
    [
        ({"op_id": "1", "data": {"title": "t"}, "owner_id": EDITOR.actor_id}, 422),
        ({"op_id": "1", "data": {"title": "t"}, "server_item_ids": ["x"]}, 422),
        ({"op_id": "1", "data": {"title": "t", "owner_id": EDITOR.actor_id}}, 422),
        ({"op_id": "1", "data": {"title": "t", "grants": [{"actor_id": "x", "role": "editor"}]}}, 403),
    ],
)
async def test_the_body_cannot_name_an_owner_or_an_item(client, body, status):
    response = await client.post("/sessions", json=body, headers=FOR_OWNER)
    assert response.status_code == status, response.text
    assert await rows(client, OWNER.actor_id) == await rows(client, EDITOR.actor_id) == []


async def test_a_refusal_by_the_policy_is_the_typed_error_and_writes_nothing(client):
    response = await client.post(
        "/sessions", json={"op_id": "1", "data": {"title": "t"}}, headers={"x-caller": AGENT.actor_id}
    )
    assert response.status_code == 403, response.text
    assert response.json()["error"]["code"] == "field_not_writable"
    assert await rows(client, OWNER.actor_id) == []
