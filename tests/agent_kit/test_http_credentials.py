"""A turn credential over HTTP, as a real non-admin caller (contract sections 3 and 6): allowed and refused."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import timedelta

import httpx
import pytest

from agent_kit.http import create_agent_app
from agent_kit.inprocess import acting_under
from agent_kit.port import AggregateRef, RemoteTools, TurnInput
from agent_kit.testing import Callback, FakeAgent, scripted_reply
from agent_kit.turns import TurnConfig, TurnRunner
from domain_state.types import ActorKind, Principal
from tests.agent_kit.turn_domain import SYSTEM, domain
from tests.agent_kit.worlds import World, make
from tests.conftest import OWNER

TIMEOUT = 5
REFUSED = b'{"error":{"code":"credential_refused","message":"credential refused","retryable":false}}'
PROMPT = "PROMPT-TEXT-7731 please add a note"
REPLY = "REPLY-TEXT-4482 done"


@dataclass
class Held:
    """What the agent was handed while it is held open: one entry per turn."""

    tools: list[RemoteTools] = field(default_factory=list)
    gate: asyncio.Event = field(default_factory=asyncio.Event)

    def token(self, index: int = 0) -> str:
        return self.tools[index].credential.get_secret_value()

    async def arrivals(self, count: int) -> None:
        async def wait() -> None:
            while len(self.tools) < count:  # noqa: ASYNC110 - no event to wait on
                await asyncio.sleep(0.005)

        await asyncio.wait_for(wait(), TIMEOUT)


def holding_agent() -> tuple[FakeAgent, Held]:
    held = Held()

    async def hold(tools: RemoteTools) -> None:
        held.tools.append(tools)
        await held.gate.wait()

    return FakeAgent([Callback(hold), *scripted_reply(REPLY)], tool_mode="remote"), held


@dataclass
class Setup:
    world: World
    runner: TurnRunner
    held: Held
    client: httpx.AsyncClient
    run_id: str

    def url(self, tail: str = "", room: str | None = None) -> str:
        return f"/rooms/{room or self.world.room}{tail}"

    async def wait_for_end(self) -> None:
        async def wait() -> None:
            while (await self.world.runs())[0]["status"] == "running":  # noqa: ASYNC110 - polls the store
                await asyncio.sleep(0.005)

        self.held.gate.set()
        await asyncio.wait_for(wait(), TIMEOUT)


@pytest.fixture
async def setup(world, runners):
    agent, held = holding_agent()
    runner = make(runners, world, agent)
    app = create_agent_app(domain, world.service, runner)
    stream = await runner.start("room", world.room, OWNER, TurnInput(text=PROMPT))
    await held.arrivals(1)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://app.test") as client:
        yield Setup(world, runner, held, client, stream.run_id)
        held.gate.set()
        await asyncio.wait_for(stream.wait(), TIMEOUT)


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def test_the_agents_own_credential_reads_and_writes_the_aggregate_it_is_for(setup):
    headers = bearer(setup.held.token())

    read = await setup.client.get(setup.url(), headers=headers)
    assert read.status_code == 200
    assert read.json()["aggregate"]["title"] == "Planning"

    write = await setup.client.post(
        setup.url("/notes"), headers=headers, json={"op_id": "w-1", "data": {"title": "From the agent"}}
    )
    assert write.status_code == 201, write.text
    note_id = next(c["id"] for c in write.json()["changed"] if c["collection"] == "notes")
    frames = await setup.world.service.history("room", setup.world.room, SYSTEM, item_id=note_id)
    actor = frames[-1].actor
    assert (actor.actor_kind, actor.agent_run_id) == (ActorKind.agent, setup.run_id)


async def test_the_credential_gives_no_more_than_the_agents_role_allows(setup):
    headers = bearer(setup.held.token())
    pinned = await setup.client.post(
        setup.url("/notes"), headers=headers, json={"op_id": "w-2", "data": {"title": "x", "pinned": True}}
    )
    assert pinned.status_code == 403
    assert pinned.json()["error"]["code"] == "field_not_writable"
    clear = await setup.client.post(setup.url("/clear_notes"), headers=headers, json={"op_id": "w-3"})
    assert clear.status_code == 403


async def mint(setup: Setup, user: Principal, run_id: str) -> str:
    credential = await setup.world.credentials.mint(
        user, AggregateRef(type="room", id=setup.world.room), run_id, setup.runner.config.credential_ttl
    )
    return credential.token.get_secret_value()


async def bad_signature(setup: Setup) -> str:
    token = setup.held.token()
    return token[:-3] + ("AAA" if not token.endswith("AAA") else "BBB")


async def expired(setup: Setup) -> str:
    token = setup.held.token()
    setup.world.clock.advance(minutes=31)
    return token


async def other_user(setup: Setup) -> str:
    """A live credential of a real run of a different person, on another room."""
    stranger = Principal(actor_id="u-stranger", actor_kind=ActorKind.human, role="owner")
    other = await setup.world.another_room("Strangers")
    stream = await setup.runner.start("room", other, stranger, TurnInput(text="not yours"))
    await setup.held.arrivals(2)
    assert stream.run_id != setup.run_id
    return setup.held.token(1)


async def other_run(setup: Setup) -> str:
    return await mint(setup, OWNER, "run-that-never-was")


async def other_aggregate(setup: Setup) -> str:
    """A live credential of a real turn, on another room."""
    other = await setup.world.another_room()
    stream = await setup.runner.start("room", other, OWNER, TurnInput(text="elsewhere"))
    await setup.held.arrivals(2)
    token = setup.held.token(1)
    assert stream.run_id != setup.run_id
    return token


async def ended_run(setup: Setup) -> str:
    token = setup.held.token()
    await setup.wait_for_end()
    return token


REFUSALS = {
    "bad_signature": bad_signature,
    "expired": expired,
    "other_user": other_user,
    "other_run": other_run,
    "other_aggregate": other_aggregate,
    "ended_run": ended_run,
}


def assert_uniform_refusal(response: httpx.Response) -> None:
    assert response.status_code == 401
    assert response.content == REFUSED
    assert response.headers["www-authenticate"] == "Bearer"


async def test_no_credential_is_refused_uniformly(setup):
    assert_uniform_refusal(await setup.client.get(setup.url()))


@pytest.mark.parametrize("header", ["Bearer", "Bearer not-a-token", "Basic dTpw", "Bearer ak1.e30.e30", "Bearer  "])
async def test_a_malformed_credential_is_refused_uniformly(setup, header):
    assert_uniform_refusal(await setup.client.get(setup.url(), headers={"Authorization": header}))


@pytest.mark.parametrize("case", sorted(REFUSALS))
async def test_a_credential_that_does_not_belong_is_refused_uniformly(setup, case):
    token = await REFUSALS[case](setup)
    assert_uniform_refusal(await setup.client.get(setup.url(), headers=bearer(token)))
    write = await setup.client.post(
        setup.url("/notes"), headers=bearer(token), json={"op_id": "x", "data": {"title": "t"}}
    )
    assert_uniform_refusal(write)
    assert (await setup.world.state())["notes"] == [], "a refused write wrote nothing"


async def test_a_refusal_is_the_same_answer_whatever_the_reason(setup):
    answers = set()
    for case in ("bad_signature", "other_user", "other_run", "other_aggregate"):
        response = await setup.client.get(setup.url(), headers=bearer(await REFUSALS[case](setup)))
        answers.add((response.status_code, response.content, response.headers["www-authenticate"]))
    missing = await setup.client.get(setup.url())
    answers.add((missing.status_code, missing.content, missing.headers["www-authenticate"]))
    assert len(answers) == 1


async def test_a_valid_credential_on_an_aggregate_that_does_not_exist_is_refused_like_any_other(setup):
    assert_uniform_refusal(await setup.client.get("/rooms/no-such-room", headers=bearer(setup.held.token())))


async def test_a_hung_store_is_a_503_and_not_a_refusal(world, runners):
    """The credential may be fine; the store did not answer in time. Saying 401 would misreport it."""
    agent, held = holding_agent()
    runner = make(runners, world, agent)
    stream = await runner.start("room", world.room, OWNER, TurnInput(text=PROMPT))
    await held.arrivals(1)
    fast = TurnRunner(
        world.service,
        agent=agent,
        credentials=world.credentials,
        tools=world.surface,
        system_principal=SYSTEM,
        config=TurnConfig(store_deadline=timedelta(milliseconds=50)),
    )
    runners.append(fast)
    original = world.service.get

    async def hang(type_name, aggregate_id, principal, *args, **kwargs):
        if principal is SYSTEM:
            await asyncio.Event().wait()
        return await original(type_name, aggregate_id, principal, *args, **kwargs)

    world.service.get = hang  # type: ignore[method-assign]
    slow_app = create_agent_app(domain, world.service, fast)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=slow_app), base_url="http://app.test") as client:
        response = await client.get(f"/rooms/{world.room}", headers=bearer(held.token()))
    world.service.get = original  # type: ignore[method-assign]
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "dependency_unavailable"
    held.gate.set()
    await asyncio.wait_for(stream.wait(), TIMEOUT)


async def test_nothing_secret_reaches_the_logs(setup, caplog):
    caplog.set_level(logging.DEBUG)
    token = setup.held.token()
    await setup.client.get(setup.url(), headers=bearer(token))
    await setup.client.post(setup.url("/notes"), headers=bearer(token), json={"op_id": "l-1", "data": {"title": "t"}})
    for refused in (token[:-3] + "AAA", "garbage"):
        await setup.client.get(setup.url(), headers=bearer(refused))
    await setup.wait_for_end()
    await setup.client.get(setup.url(), headers=bearer(token))
    text = caplog.text
    payload = token.split(".")[1]
    for secret in (token, payload, token[:-3], "PROMPT-TEXT-7731", "REPLY-TEXT-4482"):
        assert secret not in text, secret
    assert "credential refused" in text, "the server log keeps the reason"


async def test_an_in_process_call_cannot_reach_an_aggregate_other_than_its_turns(setup):
    """B3: tool calls carry verified claims instead of a token; those claims name one aggregate, and the credential
    dependency refuses any other, with the same uniform 401."""
    claims = (
        await setup.world.credentials.mint(
            OWNER, AggregateRef(type="room", id=setup.world.room), "run-direct", setup.runner.config.credential_ttl
        )
    ).claims
    other = await setup.world.another_room("Elsewhere")
    with acting_under(claims):
        assert_uniform_refusal(await setup.client.get(setup.url(room=other)))
        assert_uniform_refusal(
            await setup.client.post(
                setup.url("/notes", room=other), json={"op_id": "w-x", "data": {"title": "smuggled"}}
            )
        )
        assert (await setup.client.get(setup.url())).status_code == 200
    state = (await setup.world.service.get("room", other, SYSTEM)).aggregate
    assert state["notes"] == []


MALFORMED = b'{"op_id": '
JSON_TYPE = {"Content-Type": "application/json"}


async def test_a_body_that_is_not_json_gets_the_same_refusal_without_a_live_credential(setup):
    """N2: FastAPI parses the body before the credential dependency runs; the agent app answers a parse failure
    with the uniform 401 unless the caller proves a live credential."""
    url = setup.url("/notes")
    assert_uniform_refusal(await setup.client.post(url, content=MALFORMED, headers=JSON_TYPE))
    assert_uniform_refusal(await setup.client.post(url, content=MALFORMED, headers={**JSON_TYPE, **bearer("nope")}))
    token = await ended_run(setup)
    assert_uniform_refusal(await setup.client.post(url, content=MALFORMED, headers={**JSON_TYPE, **bearer(token)}))


async def test_a_body_that_is_not_json_is_a_422_for_the_agent_that_holds_a_live_credential(setup):
    headers = {**JSON_TYPE, **bearer(setup.held.token())}
    response = await setup.client.post(setup.url("/notes"), content=MALFORMED, headers=headers)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_failed"


@pytest.mark.parametrize("path", ["/docs", "/docs/oauth2-redirect", "/redoc", "/openapi.json"])
async def test_the_agent_app_serves_no_documentation_pages(setup, path):
    """N4: the schema is read in process (`app.openapi()`); nothing is served without a credential."""
    assert (await setup.client.get(path)).status_code == 404
