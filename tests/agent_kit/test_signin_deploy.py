"""The deploy gate for browser sign-in: optional, but complete and real when on. Values are never printed.

`problems(environ)` is what an app's config check calls: it lists every setting that is missing or wrong, by name."""

from __future__ import annotations

import pytest

from agent_kit.signin import SignInConfigError, from_environ, problems

KEY = "k" * 40
TURN_KEY = "t" * 40
SIGNIN = {
    "APP_SIGNIN": "datacrew",
    "APP_SIGNIN_ISSUER": "https://datacrew.space",
    "APP_SIGNIN_JWKS_URL": "https://datacrew.space/.well-known/jwks.json",
    "APP_SIGNIN_SSO_URL": "https://datacrew.space/api/sso/notes",
    "APP_SIGNIN_AUDIENCE": "https://notes.example.org",
    "APP_SIGNIN_COOKIE_KEY": KEY,
}


def found(**changes):
    env = {**SIGNIN, **changes}
    return problems(
        {k: v for k, v in env.items() if v is not None}, resource="notes", distinct_from={"APP_TURN_KEY": TURN_KEY}
    )


def test_a_deployment_with_browser_sign_in_complete_has_no_problems():
    assert found() == []


def test_a_deployment_without_browser_sign_in_is_still_complete():
    assert problems({}, resource="notes") == []


@pytest.mark.parametrize(
    "name",
    ["APP_SIGNIN_ISSUER", "APP_SIGNIN_JWKS_URL", "APP_SIGNIN_SSO_URL", "APP_SIGNIN_AUDIENCE", "APP_SIGNIN_COOKIE_KEY"],
)
def test_each_missing_sign_in_setting_is_named(name):
    lines = found(**{name: None})
    assert any(name in line for line in lines), lines
    assert KEY not in " ".join(lines)


def test_the_resource_has_no_default_and_the_app_passes_its_own():
    env = {k: v for k, v in SIGNIN.items()}
    with pytest.raises(SignInConfigError, match="APP_SIGNIN_RESOURCE"):
        from_environ(env)
    assert from_environ(env, resource="notes").options["resource"] == "notes"
    assert from_environ({**env, "APP_SIGNIN_RESOURCE": "wiki"}, resource="notes").options["resource"] == "wiki"


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("APP_SIGNIN_AUDIENCE", "http://notes.example.org"),
        ("APP_SIGNIN_AUDIENCE", "http://localhost:8000"),
        ("APP_SIGNIN_AUDIENCE", "http://127.0.0.1:8000"),
        ("APP_SIGNIN_JWKS_URL", "http://localhost:9000/jwks"),
        ("APP_SIGNIN_SSO_URL", "http://127.0.0.1:9000/sso"),
        ("APP_SIGNIN_ISSUER", "http://localhost:9000"),
    ],
)
def test_production_refuses_http_and_localhost(name, value):
    lines = found(**{name: value})
    assert any(name in line for line in lines), lines


def test_a_short_cookie_key_is_refused_without_printing_it():
    lines = found(APP_SIGNIN_COOKIE_KEY="too-short-secret")
    assert any("APP_SIGNIN_COOKIE_KEY" in line for line in lines)
    assert "too-short-secret" not in " ".join(lines)


def test_the_cookie_key_may_not_be_the_turn_key():
    lines = found(APP_SIGNIN_COOKIE_KEY=TURN_KEY)
    assert any("APP_SIGNIN_COOKIE_KEY" in line and "APP_TURN_KEY" in line for line in lines)
    assert TURN_KEY not in " ".join(lines)


def test_a_session_longer_than_twelve_hours_is_refused():
    assert any("APP_SIGNIN_SESSION_SECONDS" in line for line in found(APP_SIGNIN_SESSION_SECONDS="86400"))
    assert found(APP_SIGNIN_SESSION_SECONDS="3600") == []
    assert any("APP_SIGNIN_SESSION_SECONDS" in line for line in found(APP_SIGNIN_SESSION_SECONDS="soon"))
    assert any("APP_SIGNIN_SESSION_SECONDS" in line for line in found(APP_SIGNIN_SESSION_SECONDS="5"))


def test_sign_in_settings_without_the_plugin_name_are_flagged():
    env = {"APP_SIGNIN_ISSUER": "https://datacrew.space"}
    assert any("but APP_SIGNIN is not" in line for line in problems(env, resource="notes"))


def test_an_unknown_plugin_is_named():
    assert any("nope" in line for line in found(APP_SIGNIN="nope"))


def test_the_settings_read_the_sign_in_names_and_never_print_the_key():
    settings = from_environ({**SIGNIN, "APP_SIGNIN_COOKIE_KEY_PREVIOUS": "p" * 40}, resource="notes")
    assert settings is not None and settings.name == "datacrew"
    assert settings.key is not None and settings.key.get_secret_value() == KEY
    assert KEY not in repr(settings) and "p" * 40 not in repr(settings)
    assert from_environ({}, resource="notes") is None


def test_a_short_key_is_refused_by_name_in_the_settings_too():
    with pytest.raises(SignInConfigError, match="APP_SIGNIN_COOKIE_KEY_PREVIOUS"):
        from_environ({**SIGNIN, "APP_SIGNIN_COOKIE_KEY_PREVIOUS": "x"}, resource="notes")
