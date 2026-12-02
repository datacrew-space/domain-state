"""The dc-auth provider, with the dc-auth package against a test issuer: a local key set served over HTTP.
Skipped when the package is not installed (it is the optional `dc-auth` extra)."""

from __future__ import annotations

import pytest

pytest.importorskip("dc_auth")

from fastapi import FastAPI  # noqa: E402

from app.identity import IdentityConfigError, IdentityRejectedError  # noqa: E402
from app.identity_dcauth import build  # noqa: E402
from app.identity_local import LocalIssuer  # noqa: E402
from app.settings import Settings  # noqa: E402
from tests.support import serve  # noqa: E402

ISSUER = "https://issuer.example.test"
AUDIENCE = "https://app.example.test"
SCOPE = "person-a@example.test"


@pytest.fixture
def issuer() -> LocalIssuer:
    return LocalIssuer(issuer=ISSUER, audience=AUDIENCE)


@pytest.fixture
def provider(issuer):
    keys = FastAPI()

    @keys.get("/jwks.json")
    def jwks() -> dict:
        return issuer.jwks()

    with serve(keys) as url:
        options = {"audience": AUDIENCE, "issuer": ISSUER, "jwks_url": f"{url}/jwks.json"}
        yield build(Settings(auth="dc-auth", auth_options=options))


def test_a_token_from_the_configured_issuer_is_accepted(provider, issuer):
    identity = provider.authenticate(issuer.mint(subject="person-a", scope=SCOPE))
    assert (identity.actor_id, identity.scope, identity.agent) == ("person-a", SCOPE, False)


@pytest.mark.parametrize("bad", ["not-a-token", ""])
def test_garbage_is_rejected(provider, bad):
    with pytest.raises(IdentityRejectedError):
        provider.authenticate(bad)


def test_a_token_for_another_audience_is_rejected(provider):
    other = LocalIssuer(issuer=ISSUER, audience="https://elsewhere.example.test")
    with pytest.raises(IdentityRejectedError):
        provider.authenticate(other.mint(subject="person-a", scope=SCOPE))


def test_the_audience_is_required():
    with pytest.raises(IdentityConfigError):
        build(Settings(auth="dc-auth", auth_options={}))


def test_an_issuer_without_its_key_set_url_is_refused():
    with pytest.raises(IdentityConfigError):
        build(Settings(auth="dc-auth", auth_options={"audience": AUDIENCE, "issuer": ISSUER}))
