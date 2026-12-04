"""The handoff: what starts it, what is checked when it comes back, and every way it must be refused."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import time
from urllib.parse import parse_qs, urlsplit

import jwt
import pytest
from cryptography.hazmat.primitives import serialization

from agent_kit.identity import LocalIssuer
from agent_kit.signin import CookieSigner
from domain_state.stores.sqlite import SqliteStore
from tests.agent_kit.signin_support import (
    COOKIE_KEY,
    GONE,
    ISSUER,
    ORIGIN,
    STATE_RE,
    cookie_attributes,
    new_key,
    sets_cookie,
    signed_app,
)


@pytest.fixture
async def app(every_store):
    async with signed_app(every_store) as running:
        yield running


async def start(app, to=None):
    response = await app.client.get("/auth/datacrew/start", params={"next": to} if to else {})
    return response, parse_qs(urlsplit(response.headers["location"]).query)["state"][0]


async def assert_refused(app, response, status):
    assert response.status_code == status, response.text
    assert not sets_cookie(response, "__Host-app_session")
    assert (await app.client.get("/me")).status_code == 401


# ---- starting ----


async def test_start_sends_the_person_to_the_issuer_with_a_state_bound_to_this_browser(app):
    response, state = await start(app, "/#s=abc")
    assert response.status_code == 302
    location = urlsplit(response.headers["location"])
    assert f"{location.scheme}://{location.netloc}{location.path}" == f"{ISSUER}/api/sso/notes"
    assert STATE_RE.match(state) and len(state) >= 32
    attrs = cookie_attributes(response, "__Host-app_state")
    assert {"httponly", "secure", "path"} <= set(attrs) and attrs["path"] == "/" and "domain" not in attrs
    assert attrs["samesite"].lower() == "lax" and 0 < int(attrs["max-age"]) <= 600
    assert response.headers["referrer-policy"] == "no-referrer" and response.headers["cache-control"] == "no-store"


async def test_every_start_makes_a_new_state(app):
    assert (await start(app))[1] != (await start(app))[1]


# ---- the whole handoff ----


async def test_a_good_handoff_signs_the_person_in_and_returns_them_to_where_they_were(app):
    response = await app.sign_in("u-ada", to="/#s=session-1")
    assert response.status_code == 303
    assert response.headers["location"] == "/#s=session-1"
    assert "token" not in response.headers["location"] and "state" not in response.headers["location"]
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["cache-control"] == "no-store"
    session = cookie_attributes(response, "__Host-app_session")
    assert {"httponly", "secure"} <= set(session) and session["path"] == "/" and "domain" not in session
    assert session["samesite"].lower() == "lax" and int(session["max-age"]) == 12 * 3600
    assert not sets_cookie(response, "__Host-app_state"), "the one-time state cookie is cleared"
    me = await app.client.get("/me")
    assert me.status_code == 200 and me.json()["actor_id"] == "u-ada" and me.json()["scope_id"] == "u-ada"


async def test_the_session_cookie_holds_the_user_id_and_no_email(app):
    response = await app.sign_in("u-ada")
    value = app.client.cookies["__Host-app_session"]
    claims = jwt.decode(value, options={"verify_signature": False}, audience="signin-session")
    assert set(claims) <= {"user_id", "exp", "iat", "aud"} and claims["user_id"] == "u-ada"
    assert "@" not in value and response.status_code == 303
    assert claims["exp"] - claims["iat"] == 12 * 3600, "an absolute 12 hours"


async def test_the_email_is_never_the_identity(app):
    await app.sign_in("u-ada", sub="someone-else@example.org")
    assert (await app.client.get("/me")).json()["actor_id"] == "u-ada"


@pytest.mark.parametrize(
    "bad",
    [
        "https://evil.example/",
        "//evil.example",
        "/\\evil.example",
        "/%2f/evil.example",
        "javascript:alert(1)",
        "evil.example",
        "/ok\r\nSet-Cookie: x=1",
    ],
)
async def test_a_return_link_that_leaves_the_site_goes_to_the_front_page(app, bad):
    response = await app.sign_in("u-ada", to=bad)
    assert response.status_code == 303
    assert response.headers["location"] == "/"


# ---- the token ----


def other_pem(key):
    return key.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)


@pytest.mark.parametrize(
    ("name", "make"),
    [
        ("signed by another key", lambda a: a.issuer.mint(key=new_key())),
        (
            "alg none",
            lambda a: jwt.encode(a.issuer.claims(), None, algorithm="none", headers={"kid": a.issuer.kid}),
        ),
        (
            "HS256 signed with the public key",
            lambda a: jwt.encode(
                a.issuer.claims(),
                "x" * 64,
                algorithm="HS256",
                headers={"kid": a.issuer.kid},
            ),
        ),
        ("another issuer", lambda a: a.issuer.mint(iss="https://evil.example")),
        ("another audience", lambda a: a.issuer.mint(aud="https://other.example")),
        ("another resource", lambda a: a.issuer.mint(resource="wiki")),
        ("no resource", lambda a: a.issuer.mint(resource=GONE)),
        ("expired", lambda a: a.issuer.mint(exp=int(time.time()) - 60)),
        ("no expiry", lambda a: a.issuer.mint(exp=GONE)),
        ("lives too long", lambda a: a.issuer.mint(exp=int(time.time()) + 86400)),
        ("not yet valid", lambda a: a.issuer.mint(nbf=int(time.time()) + 600)),
        ("no user_id", lambda a: a.issuer.mint(user_id=GONE)),
        ("blank user_id", lambda a: a.issuer.mint(user_id="  ")),
        ("null user_id", lambda a: a.issuer.mint(user_id=None)),
        ("a number as user_id", lambda a: a.issuer.mint(user_id=12)),
        ("an email as user_id", lambda a: a.issuer.mint(user_id="ada@example.org")),
        ("a fullwidth-@ email as user_id", lambda a: a.issuer.mint(user_id="ada＠example.org")),
        ("no jti", lambda a: a.issuer.mint(jti=GONE)),
        ("an unknown key id", lambda a: a.issuer.mint(kid="nope")),
        ("garbage", lambda a: "not.a.jwt"),
    ],
)
async def test_a_token_that_does_not_check_out_signs_nobody_in(app, name, make):
    started, state = await start(app)
    response = await app.client.get("/auth/datacrew", params={"token": make(app), "state": state})
    assert response.status_code in (400, 401), f"{name}: {response.status_code}"
    await assert_refused(app, response, response.status_code)


async def test_hs256_signed_with_the_issuers_public_key_text_is_refused(app):
    """The classic confusion: the verifier is handed the public key and the token claims to be HMAC."""
    public = other_pem(app.issuer.key)

    def part(data):
        return base64.urlsafe_b64encode(json.dumps(data).encode()).rstrip(b"=").decode()

    head = part({"alg": "HS256", "typ": "JWT", "kid": app.issuer.kid})
    body = part(app.issuer.claims())
    mac = hmac.new(public, f"{head}.{body}".encode(), hashlib.sha256).digest()
    token = f"{head}.{body}.{base64.urlsafe_b64encode(mac).rstrip(b'=').decode()}"
    started, state = await start(app)
    response = await app.client.get("/auth/datacrew", params={"token": token, "state": state})
    await assert_refused(app, response, 401)


async def test_an_unreachable_key_set_is_a_503_not_a_verdict(app):
    app.keys.down = True
    response = await app.sign_in("u-ada")
    await assert_refused(app, response, 503)
    app.keys.down = False
    assert (await app.sign_in("u-ada")).status_code == 303, "and sign-in works again once the keys are back"


async def test_a_bearer_token_for_another_audience_is_refused_and_the_cookie_does_not_rescue_it(app):
    """A general dc_ token without this app's audience is not a way in (the invite list is checked at sign-in), and a
    signed-in browser's cookie never stands in for a bearer token that failed."""
    await app.sign_in("u-ada")
    foreign = {"Authorization": f"Bearer {LocalIssuer(audience='someone-else').mint(subject='u-ada')}"}
    assert (await app.client.get("/me", headers=foreign)).status_code == 401
    assert (await app.client.get("/me")).status_code == 200


# ---- state ----


async def test_a_handoff_started_by_someone_else_cannot_sign_this_browser_in(app):
    """Victim's browser follows an attacker's handoff link: the attacker's state is not in the victim's cookie."""
    attacker = await app.client.get("/auth/datacrew/start")
    attacker_state = parse_qs(urlsplit(attacker.headers["location"]).query)["state"][0]
    app.client.cookies.clear()  # the victim's browser has its own (or no) state cookie
    token = app.issuer.mint("u-attacker")
    response = await app.client.get("/auth/datacrew", params={"token": token, "state": attacker_state})
    await assert_refused(app, response, 400)
    await start(app)  # the victim then started their own sign-in: still not the attacker's state
    response = await app.client.get("/auth/datacrew", params={"token": token, "state": attacker_state})
    await assert_refused(app, response, 400)


@pytest.mark.parametrize("state", [None, "", "wrong-state", "x" * 300, "has space", "a/b"])
async def test_a_missing_or_wrong_state_is_refused(app, state):
    await start(app)
    params = {"token": app.issuer.mint("u-ada")}
    if state is not None:
        params["state"] = state
    await assert_refused(app, await app.client.get("/auth/datacrew", params=params), 400)


async def test_a_forged_state_cookie_is_refused(app):
    token = app.issuer.mint("u-ada")
    forged = CookieSigner("f" * 48).sign("signin-state", {"state": "chosen-by-attacker", "next": "/"}, ttl=600)
    app.client.cookies.set("__Host-app_state", forged)
    response = await app.client.get("/auth/datacrew", params={"token": token, "state": "chosen-by-attacker"})
    await assert_refused(app, response, 400)


async def test_an_expired_state_cookie_is_refused(app):
    now = [time.time() - 3600]
    old = CookieSigner(COOKIE_KEY, clock=lambda: now[0]).sign("signin-state", {"state": "abc", "next": "/"}, ttl=600)
    app.client.cookies.set("__Host-app_state", old)
    response = await app.client.get("/auth/datacrew", params={"token": app.issuer.mint("u-ada"), "state": "abc"})
    await assert_refused(app, response, 400)


async def test_a_session_cookie_cannot_stand_in_for_the_state_cookie(app):
    await app.sign_in("u-ada")
    session = app.client.cookies["__Host-app_session"]
    app.client.cookies.clear()
    app.client.cookies.set("__Host-app_state", session)
    response = await app.client.get("/auth/datacrew", params={"token": app.issuer.mint("u-ada"), "state": "abc"})
    await assert_refused(app, response, 400)


# ---- single use ----


async def test_a_handoff_works_once(app):
    started, state = await start(app)
    token = app.issuer.mint("u-ada")
    assert (await app.client.get("/auth/datacrew", params={"token": token, "state": state})).status_code == 303
    app.client.cookies.clear()
    started, again = await start(app)  # even with a fresh, valid state in this browser
    response = await app.client.get("/auth/datacrew", params={"token": token, "state": again})
    await assert_refused(app, response, 401)


async def test_a_replayed_token_is_refused_by_a_second_app_instance_sharing_the_store(app):
    """Two workers over one store: the first callback to create the `jti` record wins, the other is refused."""
    started, state = await start(app)
    token = app.issuer.mint("u-ada")
    assert (await app.client.get("/auth/datacrew", params={"token": token, "state": state})).status_code == 303
    async with signed_app(shared=app) as second:
        started, state = await start(second)
        response = await second.client.get("/auth/datacrew", params={"token": token, "state": state})
        await assert_refused(second, response, 401)


async def test_a_replayed_token_is_refused_after_a_restart_over_the_same_sqlite_file(tmp_path):
    database = str(tmp_path / "state.db")
    first_store = SqliteStore(database)
    async with signed_app(first_store) as first:
        started, state = await start(first)
        token = first.issuer.mint("u-ada")
        assert (await first.client.get("/auth/datacrew", params={"token": token, "state": state})).status_code == 303
        second_store = SqliteStore(database)  # a new process: its own connection to the same file
        async with signed_app(second_store, shared=first) as second:
            started, state = await start(second)
            response = await second.client.get("/auth/datacrew", params={"token": token, "state": state})
            await assert_refused(second, response, 401)
        second_store.close()
    first_store.close()


async def test_two_instances_racing_with_one_token_sign_in_exactly_one(app):
    async with signed_app(shared=app) as other:
        browsers = []
        for instance in (app, other):  # two browsers, each with its own state, holding the same stolen token
            started, state = await start(instance)
            browsers.append((instance, state))
        token = app.issuer.mint("u-ada")
        results = await asyncio.gather(
            *(i.client.get("/auth/datacrew", params={"token": token, "state": state}) for i, state in browsers)
        )
    assert sorted(r.status_code for r in results).count(303) == 1


async def test_two_requests_racing_with_one_token_sign_in_exactly_one(app):
    started, state = await start(app)
    token = app.issuer.mint("u-ada")
    results = await asyncio.gather(
        *(app.client.get("/auth/datacrew", params={"token": token, "state": state}) for _ in range(6))
    )
    assert sorted(r.status_code for r in results).count(303) == 1


async def test_a_refusal_never_repeats_the_token(app):
    started, state = await start(app)
    token = app.issuer.mint("u-ada", resource="wiki")
    response = await app.client.get("/auth/datacrew", params={"token": token, "state": state})
    assert token not in response.text and token not in str(response.headers)
    assert response.headers["cache-control"] == "no-store" and response.headers["referrer-policy"] == "no-referrer"


# ---- a person without access ----


async def test_a_person_the_issuer_turns_away_sees_a_clear_page_and_no_session(app):
    await start(app)
    response = await app.client.get("/auth/datacrew", params={"error": "access_denied"})
    assert response.status_code == 403
    assert "You do not have access" in response.text and "invite" in response.text
    await assert_refused(app, response, 403)


async def test_an_untrusted_value_is_escaped_on_the_pages(app):
    response = await app.client.get("/auth/datacrew", params={"error": "<script>alert(1)</script>"})
    assert "<script>" not in response.text and "alert(1)" not in response.text


async def test_the_audience_is_this_apps_own_origin(app):
    assert app.plugin.config.audience == ORIGIN
