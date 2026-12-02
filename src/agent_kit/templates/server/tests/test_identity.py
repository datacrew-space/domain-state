"""Who is calling: every way a token can be wrong is a 401 that says nothing about why, a person sees only their
own scope, and the local issuer's token route answers only a caller on this machine."""

from __future__ import annotations

import sys
import time
import uuid

import httpx
import jwt
import pytest

from app.identity import IdentityConfigError, load_identity
from app.settings import Settings
from tests.conftest import OTHER_SCOPE, SCOPE, Running, make_app


def forged(running: Running, *, headers: dict | None = None, **claims) -> dict[str, str]:
    """A token signed with the real key, so only what the test changed is wrong with it."""
    issuer = running.issuer
    now = int(time.time())
    body = {
        "iss": issuer.issuer,
        "aud": issuer.audience,
        "sub": "person-a",
        "email": SCOPE,
        "jti": uuid.uuid4().hex,
        "exp": now + 600,
        **claims,
    }
    head = {"kid": issuer.key_id, "typ": "at+jwt", **(headers or {})}
    body = {key: value for key, value in body.items() if value is not None}
    token = jwt.encode(body, issuer._key, algorithm="RS256", headers=head)  # the test's own issuer's key
    return {"Authorization": f"Bearer {token}"}


async def me(running: Running, headers: dict[str, str] | None) -> httpx.Response:
    return await running.client.get("/me", headers=headers or {})


async def test_a_good_token_names_its_holder_and_scope(running):
    response = await me(running, running.headers())
    assert response.status_code == 200
    assert response.json() == {"actor_id": "person-a", "role": "owner", "scope_id": SCOPE}


async def test_an_agent_token_has_the_agent_role(running):
    response = await me(running, running.headers("service-1", agent=True))
    assert response.json()["role"] == "agent:author"


async def test_scope_is_lowercased(running):
    response = await me(running, forged(running, email="Person-A@Example.Test"))
    assert response.json()["scope_id"] == "person-a@example.test"


async def test_no_token_is_a_401(running):
    assert (await me(running, None)).status_code == 401


@pytest.mark.parametrize(
    "overrides",
    [
        {"exp": int(time.time()) - 10},
        {"aud": "someone-elses-audience"},
        {"iss": "https://someone-else.example"},
        {"email": None},
        {"jti": None},
        {"sub": None},
    ],
    ids=["expired", "wrong-audience", "wrong-issuer", "no-scope", "no-jti", "no-subject"],
)
async def test_a_token_that_is_wrong_in_one_claim_is_a_401(running, overrides):
    response = await me(running, forged(running, **overrides))
    assert response.status_code == 401
    assert response.json()["detail"] == "invalid or unauthorised token"


async def test_a_token_that_is_not_an_access_token_is_a_401(running):
    assert (await me(running, forged(running, headers={"typ": "JWT"}))).status_code == 401


async def test_a_token_signed_by_another_key_is_a_401(running):
    other = make_app()[1]
    stranger = {"Authorization": f"Bearer {other.mint(subject='person-a', scope=SCOPE)}"}
    assert (await me(running, stranger)).status_code == 401


async def test_a_tampered_token_is_a_401(running):
    token = running.headers()["Authorization"].removeprefix("Bearer ")
    head, body, signature = token.split(".")
    flipped = ("A" if signature[0] != "A" else "B") + signature[1:]
    assert (await me(running, {"Authorization": f"Bearer {head}.{body}.{flipped}"})).status_code == 401


async def test_an_unsigned_token_is_a_401(running):
    unsigned = jwt.encode({"sub": "person-a", "email": SCOPE}, key="", algorithm="none")
    assert (await me(running, {"Authorization": f"Bearer {unsigned}"})).status_code == 401


async def test_a_person_sees_only_their_own_scope(running):
    record_id = await running.create_record(running.headers())
    stranger = running.headers("person-b", OTHER_SCOPE)

    assert (await running.client.get(f"/records/{record_id}", headers=stranger)).status_code == 404
    assert (await running.client.get(f"/records/{record_id}", headers=running.headers())).status_code == 200
    # the same person, with an agent credential of their own scope, sees it too
    assert (
        await running.client.get(f"/records/{record_id}", headers=running.headers("bot", agent=True))
    ).status_code == 200


async def test_the_local_token_route_answers_this_machine(running):
    response = await running.client.post("/local/token", json={"subject": "dev", "scope": SCOPE})
    assert response.status_code == 200
    assert response.json()["token_type"] == "Bearer"


async def test_the_local_token_route_refuses_a_caller_that_is_not_on_this_machine():
    app, _ = make_app()
    transport = httpx.ASGITransport(app=app, client=("203.0.113.9", 4000))
    async with httpx.AsyncClient(transport=transport, base_url="http://app.test") as client:
        response = await client.post("/local/token", json={"subject": "dev", "scope": SCOPE})
    assert response.status_code == 403
    assert "access_token" not in response.text


async def test_the_local_token_route_refuses_a_request_that_came_through_a_proxy(running):
    response = await running.client.post(
        "/local/token", json={"subject": "dev", "scope": SCOPE}, headers={"X-Forwarded-For": "198.51.100.7"}
    )
    assert response.status_code == 403


def test_an_unknown_identity_provider_is_refused_and_the_installed_ones_are_listed():
    with pytest.raises(IdentityConfigError) as refused:
        load_identity(Settings(auth="no_such_provider"))
    assert "local" in str(refused.value)


def test_a_provider_whose_package_is_missing_says_which_extra_to_install(monkeypatch):
    monkeypatch.setitem(sys.modules, "dc_auth", None)  # an import of it now fails, as if it were not installed
    monkeypatch.delitem(sys.modules, "app.identity_dcauth", raising=False)
    with pytest.raises(IdentityConfigError) as refused:
        load_identity(Settings(auth="dc-auth"))
    assert "extra" in str(refused.value)


def test_the_core_modules_import_no_auth_library():
    from pathlib import Path

    names = ("dc_auth", "dc-auth", "jwt")
    for module in ("identity.py", "main.py", "domain.py", "settings.py"):
        text = (Path(__file__).parent.parent / "app" / module).read_text(encoding="utf-8")
        imports = [line for line in text.splitlines() if line.startswith(("import ", "from "))]
        assert not [line for line in imports if any(name in line for name in names)], module
