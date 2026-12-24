"""`agent_kit.grants` over HTTP, on the example app: an agent steers a record only through a grant on it, and starts
one for a person only with that person's token."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from typing import Any

import httpx
import pytest

from agent_kit.grants import OWNER_HEADER, GrantlessToolSurface
from agent_kit.identity import LocalIdentity, LocalIssuer
from agent_kit.tools import AppToolSurface
from tests.agent_kit.grants_app import CALLER, CREATE_PATH, build_app, domain

PERSON, OTHER_PERSON = "person-a", "person-b"
EDITOR_AGENT, STRANGER_AGENT = "agent-one", "agent-two"
GRANTED = "/granted-pages"
REMOVE_EVERYWHERE = "/agent-grants/remove"


@pytest.fixture(scope="module")
def provider() -> Iterator[LocalIdentity]:
    identity = LocalIdentity(LocalIssuer())
    yield identity
    identity.close()


def op(**body: Any) -> dict[str, Any]:
    return {"op_id": uuid.uuid4().hex, **body}


@dataclass
class Running:
    client: httpx.AsyncClient
    issuer: LocalIssuer

    def token(self, subject: str, **claims: Any) -> str:
        return self.issuer.mint(subject=subject, **claims)

    def person(self, subject: str = PERSON, **claims: Any) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token(subject, **claims)}"}

    def agent(self, subject: str = EDITOR_AGENT, **claims: Any) -> dict[str, str]:
        return self.person(subject, agent=True, **claims)

    def both(self, person: str = PERSON) -> dict[str, str]:
        """The two credentials of a start on a person's behalf."""
        return {**self.agent(), OWNER_HEADER: self.token(person)}

    async def create(self, headers: dict[str, str], scope: str = PERSON, op_id: str | None = None) -> httpx.Response:
        body = {"op_id": op_id or uuid.uuid4().hex, "scope_id": scope, "data": {"title": "t"}}
        return await self.client.post(CREATE_PATH, headers=headers, json=body)

    async def made(self, headers: dict[str, str], scope: str = PERSON) -> str:
        response = await self.create(headers, scope)
        assert response.status_code == 201, response.text
        return response.json()["aggregate_id"]

    async def read(self, headers: dict[str, str], page: str) -> dict[str, Any]:
        response = await self.client.get(f"{CREATE_PATH}/{page}", headers=headers)
        assert response.status_code == 200, response.text
        return response.json()["aggregate"]

    async def version(self, page: str) -> int:
        response = await self.client.get(f"{CREATE_PATH}/{page}", headers=self.person())
        assert response.status_code == 200, response.text
        return response.json()["version"]

    async def listed(self, headers: dict[str, str], path: str = CREATE_PATH) -> list[str]:
        response = await self.client.get(path, headers=headers)
        assert response.status_code == 200, response.text
        return [row["id"] for row in response.json()["items"]]

    async def call(self, headers: dict[str, str], page: str, method: str, path: str, **body: Any) -> httpx.Response:
        body = op(base_version=await self.version(page), **body)
        return await self.client.request(method, f"{CREATE_PATH}/{page}{path}", headers=headers, json=body)

    async def grant(self, headers: dict[str, str], page: str, agent_id: str = EDITOR_AGENT) -> httpx.Response:
        return await self.call(headers, page, "POST", "/grant_agent", args={"agent_id": agent_id})

    async def add_note(self, headers: dict[str, str], page: str) -> httpx.Response:
        return await self.call(headers, page, "POST", "/notes", data={"title": "n"})


@pytest.fixture
async def running(provider: LocalIdentity) -> AsyncIterator[Running]:
    app, failed = build_app(provider)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://example.test") as client:
        yield Running(client, provider.issuer)
    assert failed == []


def kept(page: dict[str, Any]) -> list[tuple[str, str, str]]:
    return [(g["kind"], g["grantee_id"], g["role"]) for g in page["grants"] if g["verdict"] == "kept"]


# --- starting for a person ------------------------------------------------------------------------------------


async def test_a_start_with_the_owners_token_makes_that_person_the_owner(running):
    page = await running.made(running.both())
    person = running.person()
    assert kept(await running.read(person, page)) == [("agent", EDITOR_AGENT, "editor")]
    assert await running.listed(person) == [page]
    assert await running.listed(running.agent()) == []
    assert await running.listed(running.person(OTHER_PERSON)) == []
    assert await running.listed(running.agent(), GRANTED) == [page]
    assert await running.listed(running.agent(STRANGER_AGENT), GRANTED) == []


@pytest.mark.parametrize("case", ["invalid", "expired", "read only", "the agent's own", "shared tenancy", "blank"])
async def test_a_bad_owner_token_is_refused_and_nothing_is_made(running, case):
    token = {
        "invalid": lambda: "not-a-token",
        "expired": lambda: running.token(PERSON, ttl_seconds=-60),
        "read only": lambda: running.token(PERSON, viewer=True),
        "the agent's own": lambda: running.token(EDITOR_AGENT),
        "shared tenancy": lambda: running.token(PERSON, tenant="household"),
        "blank": lambda: "",
    }[case]()
    scope = EDITOR_AGENT if case == "the agent's own" else PERSON
    response = await running.create({**running.agent(), OWNER_HEADER: token}, scope)
    assert response.status_code == 403, response.text
    error = response.json()["error"]
    assert (error["code"], error["field"]) == ("field_not_writable", OWNER_HEADER), error
    for who in (running.person(), running.agent()):
        assert await running.listed(who) == []
    assert await running.listed(running.agent(), GRANTED) == []


async def test_a_missing_owner_token_is_refused_and_nothing_is_made(running):
    for headers in (running.agent(), running.agent(tenant=PERSON)):
        response = await running.create(headers, PERSON)
        assert response.status_code == 404, response.text
    assert await running.listed(running.person()) == []
    assert await running.listed(running.agent(), GRANTED) == []


async def test_the_owner_token_does_not_open_another_scope(running):
    for scope in (OTHER_PERSON, EDITOR_AGENT):
        response = await running.create(running.both(), scope)
        assert response.status_code == 404, response.text
    assert await running.listed(running.person()) == []


async def test_a_replayed_start_needs_the_owners_token_again(running):
    op_id = uuid.uuid4().hex
    first = await running.create(running.both(), op_id=op_id)
    again = await running.create(running.both(), op_id=op_id)
    assert first.json()["aggregate_id"] == again.json()["aggregate_id"]
    assert (await running.create(running.agent(), op_id=op_id)).status_code == 404


async def test_an_agent_working_for_itself_owns_what_it_makes(running):
    page = await running.made(running.agent(), EDITOR_AGENT)
    assert kept(await running.read(running.agent(), page)) == [("agent", EDITOR_AGENT, "editor")]
    assert await running.listed(running.agent()) == [page]
    assert (await running.client.get(f"{CREATE_PATH}/{page}", headers=running.person())).status_code == 404


@pytest.mark.parametrize("who", ["a person", "another route", "no credential", "twice"])
async def test_the_owner_token_is_accepted_only_from_an_agent_creating(running, who):
    token = running.token(PERSON)
    headers: list[tuple[str, str]] = [(OWNER_HEADER, token)]
    method, path = "POST", CREATE_PATH
    if who == "a person":
        headers += running.person().items()
    elif who == "another route":
        headers += running.agent().items()
        method, path = "GET", GRANTED
    elif who == "twice":
        headers += [*running.agent().items(), (OWNER_HEADER, token)]
    body = op(scope_id=PERSON, data={"title": "t"})
    response = await running.client.request(method, path, headers=headers, json=body)
    assert response.status_code == 422, response.text
    assert response.json()["error"]["field"] == OWNER_HEADER
    assert token not in response.text
    assert await running.listed(running.person()) == []


async def test_openapi_documents_the_header_on_the_create_call_only(running):
    paths = (await running.client.get("/openapi.json")).json()["paths"]
    documented = [
        (path, method)
        for path, item in paths.items()
        for method, operation in item.items()
        if any(p["name"] == OWNER_HEADER for p in operation.get("parameters", []))
    ]
    assert documented == [(CREATE_PATH, "post")]


# --- who gets in ----------------------------------------------------------------------------------------------


async def test_an_editor_agent_writes(running):
    page = await running.made(running.both())
    agent = running.agent()
    assert (await running.add_note(agent, page)).status_code == 201
    patched = await running.call(agent, page, "PATCH", "", patch={"title": "changed"})
    assert patched.status_code == 200, patched.text
    seen = await running.read(running.person(), page)
    assert (seen["title"], [n["title"] for n in seen["notes"]]) == ("changed", ["n"])


async def test_a_stranger_agent_gets_404_even_in_the_owners_tenancy(running):
    page = await running.made(running.both())
    for headers in (running.agent(STRANGER_AGENT), running.agent(STRANGER_AGENT, tenant=PERSON)):
        url = f"{CREATE_PATH}/{page}"
        statuses = {
            "read": (await running.client.get(url, headers=headers)).status_code,
            "history": (await running.client.get(f"{url}/history", headers=headers)).status_code,
            "note": (await running.add_note(headers, page)).status_code,
            "patch": (await running.call(headers, page, "PATCH", "", patch={"title": "x"})).status_code,
            "grant itself": (await running.grant(headers, page, STRANGER_AGENT)).status_code,
        }
        assert set(statuses.values()) == {404}, statuses
        assert await running.listed(headers, GRANTED) == []
    assert (await running.read(running.person(), page))["notes"] == []


def changes(own: str, other: str) -> dict[str, tuple[str, str, dict[str, Any]]]:
    """Every way to give, change or take away access."""
    new = {"kind": "agent", "grantee_id": "agent-three", "role": "editor"}
    dismiss = {"op": "set_verdict", "collection": "grants", "item_id": other, "verdict": "dismissed"}
    return {
        "create": ("POST", "/grants", {"data": new}),
        "rename": ("PATCH", f"/grants/{own}", {"patch": {"grantee_id": "agent-three"}}),
        "dismiss": ("PUT", f"/grants/{other}/verdict", {"verdict": "dismissed"}),
        "delete": ("DELETE", f"/grants/{other}", {}),
        "grant_agent": ("POST", "/grant_agent", {"args": {"agent_id": "agent-three"}}),
        "remove_agent": ("POST", "/remove_agent", {"args": {"agent_id": STRANGER_AGENT}}),
        "batch create": ("POST", "/batch", {"ops": [{"op": "create", "collection": "grants", "data": new}]}),
        "batch dismiss": ("POST", "/batch", {"ops": [dismiss]}),
    }


CHANGE_NAMES = list(changes("", ""))


async def shared_with_two(running: Running) -> tuple[str, str, str]:
    page = await running.made(running.both())
    assert (await running.grant(running.person(), page, STRANGER_AGENT)).status_code == 200
    own, other = (g["id"] for g in (await running.read(running.person(), page))["grants"])
    return page, own, other


@pytest.mark.parametrize("change", CHANGE_NAMES)
async def test_an_agent_cannot_grant(running, change):
    page, own, other = await shared_with_two(running)
    before = await running.read(running.person(), page)
    method, path, body = changes(own, other)[change]
    response = await running.call(running.agent(), page, method, path, **body)
    assert response.status_code == 403, f"{response.status_code} {response.text}"
    assert response.json()["error"]["code"] == "field_not_writable", response.text
    assert await running.read(running.person(), page) == before


@pytest.mark.parametrize("change", CHANGE_NAMES)
async def test_the_same_request_from_the_owner_gets_past_the_permission_check(running, change):
    """The control for the test above: each request is well formed, so what refused the agent was who it is."""
    page, own, other = await shared_with_two(running)
    method, path, body = changes(own, other)[change]
    response = await running.call(running.person(), page, method, path, **body)
    if change == "rename":
        assert response.json()["error"]["code"] == "guard_failed", response.text
    else:
        assert response.status_code in (200, 201), f"{response.status_code} {response.text}"


async def test_the_owner_grants_and_removes_an_agent(running):
    person, agent = running.person(), running.agent()
    page = await running.made(person)
    assert (await running.add_note(agent, page)).status_code == 404
    assert (await running.grant(person, page)).status_code == 200
    assert (await running.grant(person, page)).status_code == 200
    assert kept(await running.read(person, page)) == [("agent", EDITOR_AGENT, "editor")]
    assert (await running.add_note(agent, page)).status_code == 201
    removed = await running.call(person, page, "POST", "/remove_agent", args={"agent_id": EDITOR_AGENT})
    assert removed.status_code == 200, removed.text
    assert (await running.add_note(agent, page)).status_code == 404
    assert await running.listed(agent, GRANTED) == []


@pytest.mark.parametrize("bad", ["", "  ", "someone@example.com", " agent-one", "a\uff20b"])
async def test_an_agent_is_named_by_an_id_never_an_address_or_a_blank(running, bad):
    page = await running.made(running.person())
    response = await running.grant(running.person(), page, bad)
    assert response.status_code == 422, response.text
    assert (await running.read(running.person(), page))["grants"] == []


async def test_a_read_only_person_and_another_person_manage_no_access(running):
    page = await running.made(running.person())
    assert (await running.grant(running.person(viewer=True), page)).status_code in (403, 404)
    assert (await running.grant(running.person(OTHER_PERSON), page)).status_code == 404
    assert (await running.read(running.person(), page))["grants"] == []


async def test_removing_an_agent_everywhere_touches_only_the_persons_own_records(running):
    mine = [await running.made(running.both()), await running.made(running.both())]
    theirs = await running.made(running.both(OTHER_PERSON), OTHER_PERSON)
    body = {"agent_id": EDITOR_AGENT}
    for who in (running.agent(), running.person(viewer=True)):
        refused = await running.client.post(REMOVE_EVERYWHERE, headers=who, json=op(**body))
        assert refused.status_code == 403, refused.text
    response = await running.client.post(REMOVE_EVERYWHERE, headers=running.person(), json=op(**body))
    assert response.status_code == 200, response.text
    assert sorted(response.json()["removed"]) == sorted(mine)
    assert response.json()["failed"] == []
    assert await running.listed(running.agent(), GRANTED) == [theirs]


# --- the app's own agent --------------------------------------------------------------------------------------


@pytest.mark.parametrize("role", [CALLER, "agent:author"])
def test_the_apps_own_agent_is_offered_no_tool_that_writes_a_grant(provider, role):
    app, _ = build_app(provider)
    plain, grantless = AppToolSurface(domain), GrantlessToolSurface(domain)
    plain.bind(app)
    grantless.bind(app)
    offered = {tool.name for tool in grantless.definitions(role)}
    dropped = {tool.name for tool in plain.definitions(role)} - offered
    assert offered
    assert dropped and all("grant" in name for name in dropped), dropped
    assert not [name for name in offered if "grant" in name and "_get_" not in name], offered
