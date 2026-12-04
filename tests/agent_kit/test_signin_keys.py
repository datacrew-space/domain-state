"""The issuer's key server is outside our control, and anyone can reach the callback: a key server that hangs,
trickles, fails or is asked for keys that do not exist must not slow anything else, nor be hammered.

The key set itself (fetch, parse, the cached copy) is crew-auth's `JwksCache`; `CrewAuthKeys` only bounds how the
async callback waits for it. So these tests drive the real crew-auth cache against a misbehaving server."""

from __future__ import annotations

import asyncio
import time
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from crew_auth.jwks import JwksCache

from agent_kit.signin import CookieSigner, CrewAuthKeys, KeySetUnavailableError, UnknownKeyError
from agent_kit.signin.datacrew import DatacrewSignIn, config_from
from tests.agent_kit.jwks_server import key_server
from tests.agent_kit.signin_support import (
    COOKIE_KEY,
    ORIGIN,
    FakeIssuer,
    build_signed_app,
    signin_settings,
)

CALLBACKS = 60
DEADLINE = 1.0


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


async def test_a_key_server_that_never_answers_slows_nobody_and_refuses_every_callback_in_one_deadline():
    issuer = FakeIssuer(ORIGIN)
    with key_server(issuer.jwks) as server:
        server.mode = "hang"
        settings = signin_settings(jwks_url=server.url)
        keys = CrewAuthKeys(server.url, deadline=DEADLINE)
        plugin = DatacrewSignIn(config_from(settings), CookieSigner(COOKIE_KEY), keys=keys)
        app, _plugin, issuer, _keys, local, _store = build_signed_app(settings=settings, issuer=issuer, plugin=plugin)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url=ORIGIN) as bearer:
            starts = []
            for _ in range(CALLBACKS):
                client = httpx.AsyncClient(transport=transport, base_url=ORIGIN)
                started = await client.get("/auth/datacrew/start")
                starts.append((client, parse_qs(urlsplit(started.headers["location"]).query)["state"][0]))
            began = time.monotonic()
            callbacks = [
                asyncio.create_task(
                    client.get("/auth/datacrew", params={"token": issuer.mint(f"u-{i}"), "state": state})
                )
                for i, (client, state) in enumerate(starts)
            ]
            await asyncio.sleep(0.3)  # every callback is now waiting on the key server
            asked = time.monotonic()
            me = await bearer.get("/me", headers={"Authorization": f"Bearer {local.mint(subject='u-ada')}"})
            me_seconds = time.monotonic() - asked
            results = await asyncio.wait_for(asyncio.gather(*callbacks), timeout=12)
            took = time.monotonic() - began
        for client, _ in starts:
            await client.aclose()
    assert me.status_code == 200
    assert me_seconds < 1.0, f"a plain bearer request waited {me_seconds:.1f}s behind the sign-in callbacks"
    assert {r.status_code for r in results} == {503}
    assert took < DEADLINE + 3, f"{CALLBACKS} callbacks took {took:.1f}s: they must share one deadline, not queue"
    assert server.connections == 1, "the callbacks must share one fetch"


async def test_the_default_key_client_signs_a_person_in_through_a_real_key_server():
    issuer = FakeIssuer(ORIGIN)
    with key_server(issuer.jwks) as server:
        settings = signin_settings(jwks_url=server.url)
        plugin = DatacrewSignIn(config_from(settings), CookieSigner(COOKIE_KEY))  # no keys passed: crew-auth's
        app, _plugin, issuer, _keys, _local, _store = build_signed_app(settings=settings, issuer=issuer, plugin=plugin)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as client:
            started = await client.get("/auth/datacrew/start")
            state = parse_qs(urlsplit(started.headers["location"]).query)["state"][0]
            response = await client.get("/auth/datacrew", params={"token": issuer.mint("u-ada"), "state": state})
            me = await client.get("/me")
    assert response.status_code == 303
    assert me.json()["actor_id"] == "u-ada"


def keys_for(server, clock: Clock, **kwargs) -> CrewAuthKeys:
    options = {"deadline": 0.6, "refresh_interval": 10, "clock": clock}
    return CrewAuthKeys(server.url, **{**options, **kwargs})


@pytest.fixture
def issuer():
    return FakeIssuer(ORIGIN)


async def timed(call):
    began = time.monotonic()
    try:
        await call
    except (KeySetUnavailableError, UnknownKeyError) as err:
        return err, time.monotonic() - began
    return None, time.monotonic() - began


async def test_concurrent_callers_share_one_attempt_and_all_fail_together(issuer):
    with key_server(issuer.jwks) as server:
        server.mode = "hang"
        keys = keys_for(server, Clock())
        results = await asyncio.gather(*(timed(keys.signing_key(issuer.mint())) for _ in range(40)))
    assert all(isinstance(err, KeySetUnavailableError) for err, _ in results)
    assert max(seconds for _, seconds in results) < 2.0
    assert server.connections == 1


async def test_a_server_that_trickles_bytes_is_cut_off_at_the_deadline(issuer):
    with key_server(issuer.jwks) as server:
        server.mode = "trickle"
        err, seconds = await timed(keys_for(server, Clock()).signing_key(issuer.mint()))
    assert isinstance(err, KeySetUnavailableError)
    assert seconds < 2.0


@pytest.mark.parametrize("mode", ["error", "huge"])
async def test_an_error_or_oversized_answer_is_unavailable_not_a_verdict_on_the_token(issuer, mode):
    with key_server(issuer.jwks) as server:
        server.mode = mode
        err, _ = await timed(keys_for(server, Clock()).signing_key(issuer.mint()))
    assert isinstance(err, KeySetUnavailableError)


async def test_the_next_caller_tries_again_once_the_key_server_is_back(issuer):
    with key_server(issuer.jwks) as server:
        server.mode = "error"
        keys = keys_for(server, Clock())
        err, _ = await timed(keys.signing_key(issuer.mint()))
        assert isinstance(err, KeySetUnavailableError)
        server.mode = "ok"
        key = await keys.signing_key(issuer.mint())
    assert key.public_numbers() == issuer.key.public_key().public_numbers()


async def test_made_up_key_ids_cannot_make_the_server_refetch(issuer):
    clock = Clock()
    with key_server(issuer.jwks) as server:
        keys = keys_for(server, clock)
        await keys.signing_key(issuer.mint())
        for number in range(50):
            with pytest.raises(UnknownKeyError):
                await keys.signing_key(issuer.mint(kid=f"made-up-{number}"))
        assert server.connections == 1
        clock.now += 10.1  # at most one look per interval
        for number in range(50):
            with pytest.raises(UnknownKeyError):
                await keys.signing_key(issuer.mint(kid=f"made-up-again-{number}"))
    assert server.connections == 2


async def test_a_token_with_no_key_id_never_fetches(issuer):
    with key_server(issuer.jwks) as server:
        keys = keys_for(server, Clock())
        with pytest.raises(UnknownKeyError):
            await keys.signing_key("not-a-jwt")
    assert server.connections == 0


async def test_a_rotated_key_is_picked_up_after_the_refresh_interval(issuer):
    clock = Clock()
    newer = FakeIssuer(ORIGIN)
    with key_server(issuer.jwks) as server:
        keys = keys_for(server, clock)
        await keys.signing_key(issuer.mint())
        server.jwks = {"keys": issuer.jwks["keys"] + newer.jwks["keys"]}
        with pytest.raises(UnknownKeyError):
            await keys.signing_key(newer.mint())  # inside the interval: the cached set is used
        clock.now += 10.1
        assert await keys.signing_key(newer.mint()) is not None
        assert await keys.signing_key(issuer.mint()) is not None, "the old key still verifies"


def test_the_key_client_holds_crew_auths_cache_and_has_none_of_its_own():
    assert isinstance(CrewAuthKeys("https://issuer.example/jwks").cache, JwksCache)
