"""The per-session delegated token (issue #90): exchanged at sign-in, refreshed in its window, carried to the provider
on every turn, and accepted by the app's API as the user mdrag says it belongs to.

mdrag is a fake (`fake_mdrag`), so these tests drive the public boundary: the app's HTTP API, the turn runner and the
tool access a provider is handed.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from dataclasses import dataclass

import httpx
import pytest
from crew_auth import DelegatedTokenClient

from agent_kit.http import create_agent_app, create_user_app
from agent_kit.identity import (
    Identity,
    IdentityProvider,
    IdentityRejectedError,
    IdentityUnavailableError,
    ScopeAuthorizer,
    ScopedPrincipal,
    SessionDelegations,
    accepting_delegated_tokens,
    principal_dependency,
)
from agent_kit.port import DelegationRefusal, DelegationRefusedError, HmacTurnCredentials, TurnInput
from agent_kit.testing import FakeAgent, scripted_reply
from agent_kit.tools import AppToolSurface
from agent_kit.turns import RenewableInMemoryTurnLock, TurnConfig, TurnRunner
from domain_state.service import DomainService
from domain_state.stores.memory import InMemoryStore
from domain_state.types import ActorKind
from tests.agent_kit.fake_mdrag import ANONYMOUS_SUBJECT, APP_CREDENTIAL, BASE_URL, EXPIRES_IN, FakeMdrag
from tests.agent_kit.turn_domain import SYSTEM, domain
from tests.agent_kit.worlds import KEY
from tests.conftest import FakeClock, ctx

WINDOW_MARGIN = 120.0


class Tick:
    """The delegation clock: the client's and the sessions' own, moved by hand."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class SignedInPeople(IdentityProvider):
    """The app's own sign-in, reduced to a name: the bearer `user-a` is the person `user-a`."""

    def authenticate(self, token: str) -> Identity:
        if token not in {"user-a", "user-b"}:
            raise IdentityRejectedError("unknown person")
        return Identity(actor_id=token, scope=token)


def scoped(user_id: str) -> ScopedPrincipal:
    return ScopedPrincipal(scope=user_id, actor_id=user_id, actor_kind=ActorKind.human, role="owner")


@dataclass
class App:
    mdrag: FakeMdrag
    tick: Tick
    delegations: SessionDelegations
    runner: TurnRunner
    agent: FakeAgent
    service: DomainService
    client: httpx.AsyncClient
    rooms: dict[str, str]

    def as_(self, bearer: str | None) -> dict[str, str]:
        return {} if bearer is None else {"Authorization": f"Bearer {bearer}"}

    async def start(self, user: str, op_id: str | None = None) -> httpx.Response:
        return await self.client.post(
            f"/rooms/{self.rooms[user]}/turns",
            headers=self.as_(user),
            json={"op_id": op_id or uuid.uuid4().hex, "text": "hello"},
        )

    def delegated_tokens(self) -> list[str]:
        return [call.tools.delegated_token.get_secret_value() for call in self.agent.calls]


@pytest.fixture
async def app():
    mdrag, tick, clock = FakeMdrag(), Tick(), FakeClock()
    store = InMemoryStore()
    service = DomainService(domain, store, ScopeAuthorizer(), clock=clock, turn_lock=RenewableInMemoryTurnLock())
    rooms: dict[str, str] = {}
    for user in ("user-a", "user-b"):
        created = await service.create("room", {"title": f"{user}'s room"}, ctx(scoped(user)), scope_id=user)
        rooms[user] = created.aggregate_id
    agent = FakeAgent(scripted_reply("done"))
    surface = AppToolSurface(domain)
    runner = TurnRunner(
        service,
        agent=agent,
        credentials=HmacTurnCredentials(KEY, clock, agent_id="agent-kit", agent_role="agent:author"),
        tools=surface,
        system_principal=SYSTEM,
        config=TurnConfig(transcript_collection="transcript"),
    )
    surface.bind(create_agent_app(domain, service, runner))
    mdrag_client = DelegatedTokenClient(BASE_URL, APP_CREDENTIAL, transport=mdrag.transport(), clock=tick)
    delegations = SessionDelegations(mdrag_client, actor="agent-kit", refresh_margin=WINDOW_MARGIN, clock=tick)
    identity = accepting_delegated_tokens(SignedInPeople(), mdrag_client)
    resolve = principal_dependency(identity, person_role="owner", agent_role="agent:author")
    http_app = create_user_app(domain, service, runner, resolve, delegations=delegations)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=http_app), base_url="http://app.test")
    yield App(mdrag, tick, delegations, runner, agent, service, client, rooms)
    await client.aclose()
    await runner.aclose()
    mdrag_client.close()


async def settle(app: App, user: str, run_id: str) -> dict:
    async def ended() -> dict:
        while True:
            state = (await app.service.get("room", app.rooms[user], SYSTEM)).aggregate
            run = next(r for r in state["runs"] if r["id"] == run_id)
            if run["status"] != "running":
                return run
            await asyncio.sleep(0.005)

    return await asyncio.wait_for(ended(), 5)


# --- two users, two tokens ---------------------------------------------------------------------------------------


async def test_two_users_turns_carry_different_tokens_each_resolving_to_its_own_user(app):
    await app.delegations.sign_in("dc_user-a")
    await app.delegations.sign_in("dc_user-b")

    first, second = await app.start("user-a"), await app.start("user-b")
    assert (first.status_code, second.status_code) == (202, 202), (first.text, second.text)
    await settle(app, "user-a", first.json()["run_id"])
    await settle(app, "user-b", second.json()["run_id"])

    token_a, token_b = app.delegated_tokens()
    assert token_a.startswith("dcd_") and token_b.startswith("dcd_")
    assert token_a != token_b
    identity = accepting_delegated_tokens(SignedInPeople(), app.delegations.client)
    assert identity.authenticate(token_a).actor_id == "user-a"
    assert identity.authenticate(token_b).actor_id == "user-b"


async def test_the_token_goes_to_the_provider_whichever_tool_mode_it_runs_in(app):
    await app.delegations.sign_in("dc_user-a")
    response = await app.start("user-a")
    await settle(app, "user-a", response.json()["run_id"])
    inline = app.agent.calls[0].tools
    assert inline.mode == "inline" and inline.delegated_token is not None

    remote = FakeAgent(scripted_reply("done"), tool_mode="remote")
    runner = TurnRunner(
        app.service,
        agent=remote,
        credentials=app.runner.credentials,
        tools=_with_endpoint(app.runner.tools),
        system_principal=SYSTEM,
        config=TurnConfig(transcript_collection="transcript"),
    )
    try:
        session = app.delegations.session_for("user-a")
        stream = await runner.start(
            "room", app.rooms["user-a"], scoped("user-a"), TurnInput(text="hi"), delegation=session
        )
        await stream.wait()
    finally:
        await runner.aclose()
    assert remote.calls[0].tools.mode == "remote"
    assert remote.calls[0].tools.delegated_token.get_secret_value() == app.delegated_tokens()[0]


def _with_endpoint(surface: AppToolSurface) -> AppToolSurface:
    surface.endpoint = "http://app.test/mcp"
    return surface


async def test_a_session_keeps_one_token_across_turns(app):
    await app.delegations.sign_in("dc_user-a")
    for _ in range(2):
        response = await app.start("user-a")
        await settle(app, "user-a", response.json()["run_id"])
    first, second = app.delegated_tokens()
    assert first == second


async def test_a_token_is_refreshed_inside_its_window_and_the_next_turn_carries_the_new_one(app):
    await app.delegations.sign_in("dc_user-a")
    response = await app.start("user-a")
    await settle(app, "user-a", response.json()["run_id"])

    app.tick.advance(EXPIRES_IN - WINDOW_MARGIN / 2)  # inside the margin, before expiry
    response = await app.start("user-a")
    assert response.status_code == 202, response.text
    await settle(app, "user-a", response.json()["run_id"])

    before, after = app.delegated_tokens()
    assert before != after
    identity = accepting_delegated_tokens(SignedInPeople(), app.delegations.client)
    assert identity.authenticate(after).actor_id == "user-a"


# --- the app's API accepts a token and acts as its user ----------------------------------------------------------


async def test_a_token_reads_its_own_users_room_and_not_another_users(app):
    token_a = await _signed_in_token(app, "dc_user-a")

    own = await app.client.get(f"/rooms/{app.rooms['user-a']}", headers=app.as_(token_a))
    other = await app.client.get(f"/rooms/{app.rooms['user-b']}", headers=app.as_(token_a))

    assert own.status_code == 200, own.text  # the allow case: a provider that refuses everything fails here
    assert other.status_code == 404, other.text


async def test_a_token_cannot_start_a_turn_in_another_users_room(app):
    token_a = await _signed_in_token(app, "dc_user-a")
    response = await app.client.post(
        f"/rooms/{app.rooms['user-b']}/turns", headers=app.as_(token_a), json={"op_id": "x", "text": "hi"}
    )
    assert response.status_code == 404
    assert app.agent.calls == []


async def _signed_in_token(app: App, subject: str) -> str:
    session = await app.delegations.sign_in(subject)
    return (await session.token()).get_secret_value()


async def test_the_token_acts_as_a_person_scope_without_the_run_bypass(app):
    """`ScopeAuthorizer` skips the scope check for a principal with an `agent_run_id`: the principal made from a
    token must never carry one, whatever mdrag reports for the run."""
    token = await _signed_in_token(app, "dc_user-a")
    identity = accepting_delegated_tokens(SignedInPeople(), app.delegations.client).authenticate(token)
    assert (identity.actor_id, identity.scope, identity.agent) == ("user-a", "user-a", True)


# --- refusals ----------------------------------------------------------------------------------------------------


async def test_a_turn_for_a_user_with_no_session_is_refused_and_nothing_is_written(app):
    response = await app.start("user-a")
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "delegation_refused"
    assert response.json()["error"]["reason"] == DelegationRefusal.missing.value
    assert app.agent.calls == []
    state = (await app.service.get("room", app.rooms["user-a"], SYSTEM)).aggregate
    assert state["runs"] == []


@pytest.mark.parametrize("bearer", [None, "", "dcd_not-a-token", "dcd_" + uuid.uuid4().hex])
async def test_no_token_and_unknown_tokens_are_refused_by_the_api(app, bearer):
    response = await app.client.get(f"/rooms/{app.rooms['user-a']}", headers=app.as_(bearer))
    assert response.status_code == 401


async def test_an_anonymous_token_is_refused_by_the_api_not_treated_as_a_user(app):
    """mdrag answers `users/me` for an anonymous caller with a zeroed record and a 200."""
    session_token = "dcd_" + uuid.uuid4().hex  # one mdrag never minted: whoami answers the anonymous record
    response = await app.client.get(f"/rooms/{app.rooms['user-a']}", headers=app.as_(session_token))
    assert response.status_code == 401
    anonymous = accepting_delegated_tokens(SignedInPeople(), app.delegations.client)
    with pytest.raises(IdentityRejectedError):
        anonymous.authenticate(session_token)


async def test_signing_in_with_a_credential_mdrag_resolves_to_no_user_is_refused(app):
    with pytest.raises(DelegationRefusedError) as refused:
        await app.delegations.sign_in(ANONYMOUS_SUBJECT)
    assert refused.value.reason is DelegationRefusal.anonymous


async def test_signing_in_with_a_credential_mdrag_refuses_is_refused(app):
    with pytest.raises(DelegationRefusedError) as refused:
        await app.delegations.sign_in("dc_nobody")
    assert refused.value.reason is DelegationRefusal.refused


async def test_an_expired_token_that_cannot_be_refreshed_is_refused_with_a_sign_in_again_reason(app):
    await app.delegations.sign_in("dc_user-a")
    app.tick.advance(EXPIRES_IN + 1)

    response = await app.start("user-a")

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "delegation_refused"
    assert response.json()["error"]["reason"] == DelegationRefusal.expired.value
    assert app.agent.calls == []
    with pytest.raises(DelegationRefusedError):
        app.delegations.session_for("user-a")  # the dead session is dropped


async def test_a_token_whose_refresh_window_has_closed_is_refused(app):
    session = await app.delegations.sign_in("dc_user-a")
    app.mdrag.close_refresh_window((await session.token()).get_secret_value())
    app.tick.advance(EXPIRES_IN - WINDOW_MARGIN / 2)

    response = await app.start("user-a")

    assert response.status_code == 401
    assert response.json()["error"]["reason"] == DelegationRefusal.refresh_expired.value
    assert app.agent.calls == []


async def test_a_token_that_is_not_yet_in_its_window_is_used_as_is(app):
    session = await app.delegations.sign_in("dc_user-a")
    first = (await session.token()).get_secret_value()
    app.tick.advance(EXPIRES_IN - WINDOW_MARGIN - 1)
    assert (await session.token()).get_secret_value() == first
    assert sum(1 for r in app.mdrag.requests if r.url.path == "/api/v1/apps/token") == 1


async def test_an_expired_token_is_refused_by_the_api(app):
    token = await _signed_in_token(app, "dc_user-a")
    own = f"/rooms/{app.rooms['user-a']}"
    assert (await app.client.get(own, headers=app.as_(token))).status_code == 200
    app.mdrag.expire(token)
    assert (await app.client.get(own, headers=app.as_(token))).status_code == 401


async def test_a_slow_or_down_mdrag_is_unavailable_not_a_verdict_on_the_token(app):
    token = await _signed_in_token(app, "dc_user-a")
    app.mdrag.down = True
    identity = accepting_delegated_tokens(SignedInPeople(), app.delegations.client)
    with pytest.raises(IdentityUnavailableError):
        identity.authenticate(token)
    response = await app.client.get(f"/rooms/{app.rooms['user-a']}", headers=app.as_(token))
    assert response.status_code == 503


async def test_a_person_signing_in_the_ordinary_way_still_works(app):
    response = await app.client.get(f"/rooms/{app.rooms['user-a']}", headers=app.as_("user-a"))
    assert response.status_code == 200
    assert (await app.client.get(f"/rooms/{app.rooms['user-b']}", headers=app.as_("user-a"))).status_code == 404


# --- the token is a secret ---------------------------------------------------------------------------------------


async def test_the_token_appears_in_no_log_event_stored_record_repr_or_error_text(app, caplog):
    caplog.set_level(1)  # everything, on the root logger
    secrets: list[str] = []
    seen: list[str] = []

    refused = await app.start("user-b")  # no session: the refusal body is checked too
    seen.append(refused.text)
    session = await app.delegations.sign_in("dc_user-a")
    stream = await app.runner.start(
        "room", app.rooms["user-a"], scoped("user-a"), TurnInput(text="hello"), delegation=session
    )
    seen += [event.model_dump_json() for event in [e async for e in stream]]
    await stream.wait()
    secrets.append((await session.token()).get_secret_value())

    app.tick.advance(EXPIRES_IN - WINDOW_MARGIN / 2)  # a refresh, so the second token is covered too
    response = await app.start("user-a")
    await settle(app, "user-a", response.json()["run_id"])
    secrets.append((await session.token()).get_secret_value())
    assert len(set(secrets)) == 2

    # A stateless agent makes the runner store a transcript; it must hold no token either.
    stateless = TurnRunner(
        app.service,
        agent=FakeAgent(scripted_reply("done"), stateful=False),
        credentials=app.runner.credentials,
        tools=app.runner.tools,
        system_principal=SYSTEM,
        config=TurnConfig(transcript_collection="transcript"),
    )
    try:
        stream = await stateless.start(
            "room", app.rooms["user-a"], scoped("user-a"), TurnInput(text="hello"), delegation=session
        )
        await stream.wait()
    finally:
        await stateless.aclose()
    assert (await app.service.get("room", app.rooms["user-a"], SYSTEM)).aggregate["transcript"]

    tools = app.agent.calls[0].tools
    seen += [repr(tools), str(tools), repr(session), str(session), repr(app.delegations)]
    state = (await app.service.get("room", app.rooms["user-a"], SYSTEM)).aggregate
    seen.append(json.dumps(state, default=str))
    seen.append(caplog.text)
    app.mdrag.down = True
    with pytest.raises(IdentityUnavailableError) as unavailable:
        accepting_delegated_tokens(SignedInPeople(), app.delegations.client).authenticate(secrets[0])
    seen.append(repr(unavailable.value))
    app.tick.advance(EXPIRES_IN)
    with pytest.raises(DelegationRefusedError) as expired:
        await session.token()
    seen += [str(expired.value), repr(expired.value)]
    seen.append(caplog.text)

    for secret in secrets:
        assert not [text for text in seen if secret in text]
