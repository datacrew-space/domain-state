"""Who a request is once a person has signed in: the session cookie, the bearer token, and the rule between them."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from fastapi import Depends, FastAPI

from agent_kit.identity import LocalIdentity, ScopedPrincipal
from agent_kit.signin import CookieSigner, cookie_principal_dependency
from tests.agent_kit.signin_support import COOKIE_KEY, ORIGIN, cookie_attributes, signed_app


@pytest.fixture
async def app(every_store):
    async with signed_app(every_store) as running:
        yield running


PATH = "/notes"


def create(app, headers):
    return app.client.post(PATH, headers=headers)


# ---- the cookie speaks for the person ----


async def test_without_a_cookie_or_token_the_caller_is_not_signed_in(app):
    assert (await app.client.get("/me")).status_code == 401


async def test_the_cookie_is_read_as_the_person_and_marked_a_person_not_an_agent(app):
    await app.sign_in("u-ada")
    body = (await app.client.get("/me")).json()
    assert body == {"actor_id": "u-ada", "role": "owner", "scope_id": "u-ada"}


async def test_a_person_has_the_same_owner_id_by_cookie_and_by_token(app):
    """The same record is theirs through either: made with the cookie, read with a bearer token for the same person."""
    await app.sign_in("u-ada")
    made = await create(app, app.same_origin())
    assert made.status_code in (200, 201), made.text
    session_id = made.json()["id"]
    by_token = await app.client.get(f"{PATH}/{session_id}", headers={**app.bearer("u-ada"), "Cookie": ""})
    assert by_token.status_code == 200
    assert (await app.client.get("/me", headers=app.bearer("u-ada"))).json()["actor_id"] == "u-ada"


async def test_another_person_signed_in_on_the_same_browser_sees_nothing_of_the_first(app):
    await app.sign_in("u-ada")
    made = await create(app, app.same_origin())
    session_id = made.json()["id"]
    await app.client.post("/auth/signout", headers=app.same_origin())
    await app.sign_in("u-bob")
    assert (await app.client.get("/me")).json()["actor_id"] == "u-bob"
    assert (await app.client.get(f"{PATH}/{session_id}")).status_code == 404


# ---- a bad cookie ----


async def test_a_forged_cookie_is_not_a_session(app):
    forged = CookieSigner("f" * 48).sign("signin-session", {"user_id": "u-ada"}, ttl=600)
    app.client.cookies.set("__Host-app_session", forged)
    assert (await app.client.get("/me")).status_code == 401


async def test_an_expired_cookie_is_not_a_session(app):
    old = CookieSigner(COOKIE_KEY, clock=lambda: 1_000_000.0).sign("signin-session", {"user_id": "u-ada"}, ttl=600)
    app.client.cookies.set("__Host-app_session", old)
    assert (await app.client.get("/me")).status_code == 401


async def test_a_state_cookie_is_not_a_session(app):
    app.client.cookies.set(
        "__Host-app_session", CookieSigner(COOKIE_KEY).sign("signin-state", {"user_id": "u-ada"}, ttl=600)
    )
    assert (await app.client.get("/me")).status_code == 401


@pytest.mark.parametrize("user_id", ["ada@example.org", "", "  ", 7, None])
async def test_a_validly_signed_cookie_without_a_usable_user_id_is_not_a_session(app, user_id):
    value = CookieSigner(COOKIE_KEY).sign("signin-session", {"user_id": user_id}, ttl=600)
    app.client.cookies.set("__Host-app_session", value)
    assert (await app.client.get("/me")).status_code == 401


async def test_the_cookie_lives_at_most_twelve_hours_and_is_not_renewed_by_use(app):
    await app.sign_in("u-ada")
    again = await app.client.get("/me")
    assert again.status_code == 200 and "set-cookie" not in again.headers
    assert int(cookie_attributes(await app.sign_in("u-ada"), "__Host-app_session")["max-age"]) <= 12 * 3600


# ---- bearer and cookie together ----


async def test_a_bad_bearer_token_never_falls_back_to_the_cookie(app):
    await app.sign_in("u-ada")
    for header in ("Bearer not-a-token", "Bearer ", "Basic abc", "Token x", "", "Bearer"):
        response = await app.client.get("/me", headers={"Authorization": header})
        assert response.status_code == 401, header
    assert (await app.client.get("/me")).status_code == 200, "the cookie itself is fine"


async def test_a_bad_bearer_write_with_a_good_cookie_writes_nothing(app):
    await app.sign_in("u-ada")
    response = await create(app, {**app.same_origin(), "Authorization": "Bearer nope"})
    assert response.status_code == 401


async def test_a_good_bearer_token_is_that_token_s_person_whatever_the_cookie_says(app):
    await app.sign_in("u-ada")
    assert (await app.client.get("/me", headers=app.bearer("u-bob"))).json()["actor_id"] == "u-bob"


async def test_agent_bearer_tokens_still_work_and_are_agents(app):
    plain = type(app.client)(transport=app.client._transport, base_url=ORIGIN)
    body = (await plain.get("/me", headers=app.bearer("agent-1", agent=True))).json()
    assert body["actor_id"] == "agent-1" and body["role"] == "agent"
    assert (await plain.get("/me", headers=app.bearer("u-ada"))).json()["role"] == "owner"


def viewer_client(app, **roles):
    resolve = cookie_principal_dependency(
        LocalIdentity(app.local), app.plugin, person_role="owner", agent_role="agent", **roles
    )
    small = FastAPI()

    @small.get("/me")
    async def me(principal: ScopedPrincipal = Depends(resolve)) -> dict[str, str]:  # noqa: B008 (a FastAPI dependency)
        return {"role": principal.role, "scope": principal.scope}

    return httpx.AsyncClient(transport=httpx.ASGITransport(app=small), base_url=ORIGIN)


async def test_a_viewer_bearer_token_gets_the_viewer_role_and_a_person_keeps_theirs(app):
    async with viewer_client(app, viewer_role="viewer") as client:
        viewer = (await client.get("/me", headers=app.bearer("u-vi", tenant="t1", viewer=True))).json()
        person = (await client.get("/me", headers=app.bearer("u-ada"))).json()
    assert viewer["role"] == "viewer"
    assert person["role"] == "owner"


async def test_a_viewer_bearer_token_is_refused_not_promoted_when_no_viewer_role_is_named(app):
    async with viewer_client(app) as client:
        response = await client.get("/me", headers=app.bearer("u-vi", viewer=True))
    assert response.status_code == 403


async def test_a_cookie_session_is_never_the_viewer_role(app):
    await app.sign_in("u-ada")
    async with viewer_client(app, viewer_role="viewer") as client:
        client.cookies.update(app.client.cookies)
        assert (await client.get("/me")).json()["role"] == "owner"


# ---- cross-site writes ----


@pytest.mark.parametrize(
    "headers",
    [
        {"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"},
        {"Origin": "https://evil.example"},
        {"Sec-Fetch-Site": "cross-site"},
        {"Sec-Fetch-Site": "same-site", "Origin": ORIGIN},
        {"Origin": "null"},
        {},
    ],
)
async def test_a_write_made_with_the_cookie_from_another_site_is_refused(app, headers):
    await app.sign_in("u-ada")
    response = await create(app, headers)
    assert response.status_code == 403
    assert (await app.client.get(PATH)).status_code != 500
    mine = await create(app, app.same_origin())
    assert mine.status_code in (200, 201), "while this site's own page can write"


async def test_reads_with_the_cookie_need_no_origin(app):
    await app.sign_in("u-ada")
    assert (await app.client.get("/me")).status_code == 200


async def test_a_bearer_write_needs_no_origin(app):
    plain = type(app.client)(transport=app.client._transport, base_url=ORIGIN)
    made = await plain.post(PATH, headers=app.bearer("u-ada"))
    assert made.status_code in (200, 201), made.text


# ---- sign out and the session description ----


async def test_the_session_description_says_whether_the_browser_is_signed_in(app):
    out = (await app.client.get("/auth/session")).json()
    assert out["signed_in"] is False and out["start_url"] == "/auth/datacrew/start" and out["expires_at"] is None
    await app.sign_in("u-ada")
    response = await app.client.get("/auth/session")
    assert response.json()["signed_in"] is True and response.json()["expires_at"] > 0
    assert response.headers["cache-control"] == "no-store"
    assert "u-ada" not in response.text


async def test_signing_out_ends_the_session_in_this_browser(app):
    await app.sign_in("u-ada")
    response = await app.client.post("/auth/signout", headers=app.same_origin())
    assert response.status_code == 204
    assert "Max-Age=0" in "".join(response.headers.get_list("set-cookie"))
    assert (await app.client.get("/me")).status_code == 401
    assert (await app.client.get("/auth/session")).json()["signed_in"] is False


async def test_signing_out_from_another_site_is_refused(app):
    await app.sign_in("u-ada")
    for headers in ({"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"}, {}):
        assert (await app.client.post("/auth/signout", headers=headers)).status_code == 403
    assert (await app.client.get("/me")).status_code == 200


# ---- the module names no app ----


def test_the_module_names_no_app():
    src = Path(__file__).resolve().parents[2] / "src" / "agent_kit" / "signin"
    for path in src.glob("*.py"):
        assert "grill" not in path.read_text(encoding="utf-8").lower(), f"{path.name} names an app"
