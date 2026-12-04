"""Browser sign-in is the imported `agent_kit.signin`: the app ships no sign-in or key-set files of its own, turns it on
with settings, and its routes answer. The flow itself is tested in domain-state, not copied here."""

from __future__ import annotations

from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from agent_kit.identity import LocalIdentity, LocalIssuer
from agent_kit.plugins import load_agent
from agent_kit.signin import from_environ as signin_from_environ
from agent_kit.signin import load_signin
from pydantic import SecretStr

from app.domain import DOMAIN_NAME
from app.main import build_app, open_store
from app.settings import Settings, SettingsError, from_environ

ENVIRON = {
    "APP_AUTH": "local",
    "APP_SIGNIN": "datacrew",
    "APP_SIGNIN_ISSUER": "https://issuer.example",
    "APP_SIGNIN_JWKS_URL": "https://issuer.example/.well-known/jwks.json",
    "APP_SIGNIN_SSO_URL": "https://issuer.example/sso/app",
    "APP_SIGNIN_AUDIENCE": "https://app.example",
    "APP_SIGNIN_COOKIE_KEY": "k" * 40,
}
APP_DIR = Path(__file__).resolve().parents[1] / "app"


def build(signin_on: bool) -> httpx.AsyncClient:
    signin = signin_from_environ(ENVIRON, resource=DOMAIN_NAME) if signin_on else None
    config = Settings(database=":memory:", agent={"plugin": "echo"}, signin=signin)
    app = build_app(
        config,
        identity=LocalIdentity(LocalIssuer()),
        agent=load_agent(config.agent),
        store=open_store(config.database),
        signin=load_signin(signin) if signin else None,
    )
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://app.example")


async def test_with_sign_in_on_the_app_sends_a_person_to_the_issuer_and_says_it_is_signed_out():
    async with build(True) as client:
        started = await client.get("/auth/datacrew/start")
        assert started.status_code == 302
        location = urlsplit(started.headers["location"])
        assert f"{location.scheme}://{location.netloc}{location.path}" == "https://issuer.example/sso/app"
        assert parse_qs(location.query)["state"]
        assert (await client.get("/auth/session")).json()["signed_in"] is False
        assert (await client.get("/me")).status_code == 401


async def test_with_sign_in_off_the_routes_are_absent():
    async with build(False) as client:
        assert (await client.get("/auth/session")).status_code == 404
        assert (await client.get("/auth/datacrew/start")).status_code == 404


def test_the_resource_defaults_to_the_apps_own_name_and_settings_carry_no_key_in_their_repr():
    settings = from_environ(ENVIRON)
    assert settings.signin is not None and settings.signin.options["resource"] == DOMAIN_NAME
    assert isinstance(settings.signin.key, SecretStr) and "k" * 40 not in repr(settings)


def test_the_cookie_key_may_not_be_the_turn_key():
    with pytest.raises(SettingsError, match="APP_SIGNIN_COOKIE_KEY"):
        from_environ({**ENVIRON, "APP_TURN_KEY": "k" * 40})


def test_the_app_ships_no_sign_in_or_key_set_files():
    names = sorted(path.name for path in APP_DIR.glob("*.py"))
    assert not [n for n in names if "signin" in n or "jwks" in n or "session" in n], names
