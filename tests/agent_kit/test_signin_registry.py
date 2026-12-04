"""Sign-in providers are entry points of the group `agent_kit.signin`, chosen by `APP_SIGNIN`, as identity providers
are of `agent_kit.identity`."""

from __future__ import annotations

import pytest
from agent_kit.signin import ENTRY_POINT_GROUP, BrowserSignIn, SignInConfigError, available_signins, load_signin
from agent_kit.signin.datacrew import DatacrewSignIn

from tests.agent_kit.signin_support import signin_settings


def test_the_group_is_agent_kit_signin_and_datacrew_is_registered():
    assert ENTRY_POINT_GROUP == "agent_kit.signin"
    assert "datacrew" in available_signins()


def test_the_named_provider_is_built_from_the_settings():
    provider = load_signin(signin_settings())
    assert isinstance(provider, DatacrewSignIn) and isinstance(provider, BrowserSignIn)


def test_an_unknown_provider_is_named_with_the_installed_ones():
    settings = signin_settings()
    unknown = type(settings)(name="nope", options=settings.options, key=settings.key)
    with pytest.raises(SignInConfigError, match="nope") as err:
        load_signin(unknown)
    assert "datacrew" in str(err.value)


def test_a_provider_with_a_missing_cookie_key_is_refused_by_name():
    settings = signin_settings()
    keyless = type(settings)(name="datacrew", options=settings.options, key=None)
    with pytest.raises(SignInConfigError, match="APP_SIGNIN_COOKIE_KEY"):
        load_signin(keyless)
