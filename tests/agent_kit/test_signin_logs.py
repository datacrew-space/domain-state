"""No handoff token and no cookie key reaches a log or a response. The access-log case runs on a real server, in the
order a deployment starts it."""

from __future__ import annotations

from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi import FastAPI

from domain_state.stores.memory import InMemoryStore
from tests.agent_kit.serving import free_port, serve
from tests.agent_kit.signin_support import (
    COOKIE_KEY,
    ORIGIN,
    SESSION_COOKIE,
    STATE_COOKIE,
    FakeIssuer,
    build_signed_app,
    make_signin,
    signed_app,
    signin_settings,
)


@pytest.mark.parametrize("case", ["accepted", "refused-state", "overlong-token", "wrong-method", "error-in-route"])
def test_the_access_log_does_not_record_the_token_or_the_state(capsys, monkeypatch, case):
    """Reads what uvicorn's own access logger prints, for each way a request can leave the route."""
    port = free_port()
    app, plugin, issuer, _keys, _local, _store = build_signed_app(settings=signin_settings(f"http://127.0.0.1:{port}"))
    with serve(app, log_level="info", port=port) as url, httpx.Client(base_url=url) as client:
        started = client.get("/auth/datacrew/start?next=/%23s=abc", follow_redirects=False)
        state = parse_qs(urlsplit(started.headers["location"]).query)["state"][0]
        token = issuer.mint("u-ada", aud=url)
        client.cookies.set(STATE_COOKIE, started.cookies[STATE_COOKIE])
        if case == "refused-state":
            state = state[::-1]
        if case == "overlong-token":
            token += "x" * 9000
        if case == "error-in-route":

            async def broken(_token: str) -> None:
                raise RuntimeError("broken on purpose")

            monkeypatch.setattr(plugin, "verify_handoff", broken)
        method = "POST" if case == "wrong-method" else "GET"
        answered = client.request(method, f"/auth/datacrew?token={token}&state={state}", follow_redirects=False)
    expected = {
        "accepted": 303,
        "refused-state": 400,
        "overlong-token": 422,
        "wrong-method": 405,
        "error-in-route": 500,
    }
    assert answered.status_code == expected[case], answered.text
    printed = capsys.readouterr()
    assert "/auth/datacrew?token=REDACTED&state=REDACTED" in printed.out, f"not logged as expected: {printed.out}"
    logged = printed.out + printed.err
    assert token not in logged and token.split(".")[1] not in logged
    assert state not in logged


@pytest.mark.parametrize(
    "override",
    [{}, {"resource": "wiki"}, {"iss": "https://evil.example"}, {"user_id": "ada@example.org"}],
    ids=["accepted", "wrong-resource", "wrong-issuer", "email-as-user-id"],
)
async def test_neither_the_token_nor_a_cookie_key_is_logged_or_answered(caplog, override):
    async with signed_app() as app:
        with caplog.at_level("DEBUG"):
            started = await app.client.get("/auth/datacrew/start")
            state = parse_qs(urlsplit(started.headers["location"]).query)["state"][0]
            token = app.issuer.mint(**{"user_id": "u-ada", **override})
            response = await app.client.get("/auth/datacrew", params={"token": token, "state": state})
            replay = await app.client.get("/auth/datacrew", params={"token": token, "state": state})
            session = await app.client.get("/auth/session")
        cookies = [app.client.cookies.get(SESSION_COOKIE) or "", app.client.cookies.get(STATE_COOKIE) or ""]
    # The test client logs the URL it asked for (token and all); the app under test is every other logger.
    ours = [r for r in caplog.records if not r.name.startswith(("httpx", "httpcore"))]
    surfaces = [r.getMessage() + str(r.exc_info) for r in ours]
    for answered in (started, response, replay, session):
        surfaces.append(answered.text + str(answered.headers))
    joined = "\n".join(surfaces)
    assert token not in joined and token.split(".")[1] not in joined and token.split(".")[2] not in joined
    assert COOKIE_KEY not in joined
    assert not any(cookie and cookie in "\n".join(r.getMessage() for r in caplog.records) for cookie in cookies)


async def _observed_sign_in(*, bad_state: bool):
    """A sign-in through an app whose routes carry a refusal observer; returns (reasons seen, token, response)."""
    reasons: list[str] = []

    async def observe(reason: str) -> None:
        reasons.append(reason)

    config = signin_settings()
    issuer = FakeIssuer(config.options["audience"])
    plugin = make_signin(config, issuer)
    app = FastAPI()
    app.include_router(plugin.routes(InMemoryStore(), on_refusal=observe))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as client:
        started = await client.get("/auth/datacrew/start")
        state = parse_qs(urlsplit(started.headers["location"]).query)["state"][0]
        token = issuer.mint("u-ada")
        response = await client.get(
            "/auth/datacrew", params={"token": token, "state": "x" * len(state) if bad_state else state}
        )
    return reasons, token, response


async def test_a_refused_callback_tells_the_observer_why_without_the_token():
    reasons, token, response = await _observed_sign_in(bad_state=True)
    assert response.status_code == 400
    assert len(reasons) == 1 and reasons[0]
    assert token not in reasons[0] and "u-ada" not in reasons[0]


async def test_a_good_sign_in_does_not_call_the_observer():
    reasons, _token, response = await _observed_sign_in(bad_state=False)
    assert response.status_code == 303
    assert reasons == []
