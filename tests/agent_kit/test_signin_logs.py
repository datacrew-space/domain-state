"""No handoff token and no cookie key reaches a log or a response. The access-log case runs on a real server, in the
order a deployment starts it."""

from __future__ import annotations

import logging
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from tests.agent_kit.serving import free_port, serve
from tests.agent_kit.signin_support import (
    COOKIE_KEY,
    SESSION_COOKIE,
    STATE_COOKIE,
    build_signed_app,
    signed_app,
    signin_settings,
)


class Collect(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())


def test_the_access_log_does_not_record_the_token_or_the_state():
    port = free_port()
    app, _plugin, issuer, _keys, _local, _store = build_signed_app(settings=signin_settings(f"http://127.0.0.1:{port}"))
    collected = Collect()
    access = logging.getLogger("uvicorn.access")
    with serve(app, log_level="info", port=port) as url:
        access.addHandler(collected)
        try:
            with httpx.Client(base_url=url) as client:
                started = client.get("/auth/datacrew/start?next=/%23s=abc", follow_redirects=False)
                state = parse_qs(urlsplit(started.headers["location"]).query)["state"][0]
                token = issuer.mint("u-ada", aud=url)
                client.cookies.set(STATE_COOKIE, started.cookies[STATE_COOKIE])
                client.get(f"/auth/datacrew?token={token}&state={state}", follow_redirects=False)
        finally:
            access.removeHandler(collected)
    joined = "\n".join(collected.lines)
    assert "/auth/datacrew" in joined, f"the request was not logged at all: {collected.lines}"
    assert token not in joined and token.split(".")[1] not in joined
    assert state not in joined


@pytest.mark.parametrize(
    "override",
    [{}, {"resource": "wiki"}, {"iss": "https://evil.example"}, {"user_id": "ada@example.org"}],
    ids=["accepted", "wrong-resource", "wrong-issuer", "email-as-user-id"],
)
async def test_neither_the_token_nor_a_cookie_key_is_logged_or_answered(caplog, override):
    async with signed_app() as app:
        with caplog.at_level(logging.DEBUG):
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
    if override:
        assert any("refused" in r.getMessage() for r in ours), "a refusal leaves a reason in the log"
