"""The dc-auth provider, with the dc-auth package against a test issuer: a local key set served over HTTP.
Skipped when the package is not installed (it is the optional `dc-auth` extra).

Tenancy and attribution come from the immutable user id and never from an email address."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

pytest.importorskip("dc_auth")

from fastapi import FastAPI  # noqa: E402

from app.identity import IdentityConfigError, IdentityRejectedError  # noqa: E402
from app.identity_dcauth import DcAuthIdentity, build  # noqa: E402
from app.identity_local import LocalIssuer  # noqa: E402
from app.settings import Settings  # noqa: E402
from tests.support import serve  # noqa: E402

ISSUER = "https://issuer.example.test"
AUDIENCE = "https://app.example.test"
# dc-auth 0.3.1 still requires an email claim on an access token; this adapter must ignore it.
EMAIL = {"email": "someone@example.test"}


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


def test_a_token_from_the_configured_issuer_is_accepted_and_scoped_to_its_user_id(provider, issuer):
    identity = provider.authenticate(issuer.mint(subject="user-1", extra_claims=EMAIL))
    assert (identity.actor_id, identity.scope, identity.agent) == ("user-1", "user-1", False)


def test_the_email_is_neither_read_nor_used(provider, issuer):
    first = provider.authenticate(issuer.mint(subject="user-1", extra_claims={"email": "a@example.test"}))
    changed = provider.authenticate(issuer.mint(subject="user-1", extra_claims={"email": "b@example.test"}))
    reassigned = provider.authenticate(issuer.mint(subject="user-2", extra_claims={"email": "a@example.test"}))
    assert first == changed
    assert reassigned.scope != first.scope


@pytest.mark.parametrize("bad", ["not-a-token", ""])
def test_garbage_is_rejected(provider, bad):
    with pytest.raises(IdentityRejectedError):
        provider.authenticate(bad)


def test_a_token_whose_user_id_is_an_email_is_rejected(provider, issuer):
    with pytest.raises(IdentityRejectedError):
        provider.authenticate(issuer.mint(subject="someone@example.test", extra_claims=EMAIL))


def test_a_token_for_another_audience_is_rejected(provider):
    other = LocalIssuer(issuer=ISSUER, audience="https://elsewhere.example.test")
    with pytest.raises(IdentityRejectedError):
        provider.authenticate(other.mint(subject="user-1", extra_claims=EMAIL))


def test_the_audience_is_required():
    with pytest.raises(IdentityConfigError):
        build(Settings(auth="dc-auth", auth_options={}))


def test_an_issuer_without_its_key_set_url_is_refused():
    with pytest.raises(IdentityConfigError):
        build(Settings(auth="dc-auth", auth_options={"audience": AUDIENCE, "issuer": ISSUER}))


class StubVerifier:
    """Stands in for dc-auth's verifier, to give the adapter claims the installed version cannot produce."""

    def __init__(self, **claims) -> None:
        self.claims = SimpleNamespace(**claims)

    def verify(self, token: str) -> SimpleNamespace:
        return self.claims


def authenticate(**claims):
    return DcAuthIdentity(StubVerifier(**claims)).authenticate("token")


@pytest.mark.parametrize(
    "user_id",
    ["", "   ", None, 7, "a@b.test", "a\uff20b.test", "a\ufe6bb.test"],
    ids=["empty", "blank", "none", "not-text", "email", "fullwidth-at", "small-at"],
)
def test_a_user_id_that_is_blank_not_text_or_email_like_is_refused(user_id):
    with pytest.raises(IdentityRejectedError):
        authenticate(user_id=user_id, token_type="access", email="x@example.test")


def test_a_claims_object_that_says_the_user_id_is_not_immutable_is_refused():
    with pytest.raises(IdentityRejectedError):
        authenticate(user_id="user-1", token_type="access", user_id_immutable=False)


def test_a_claims_object_that_says_the_user_id_is_immutable_is_accepted_with_no_email():
    identity = authenticate(user_id="user-1", token_type="access", user_id_immutable=True)
    assert (identity.actor_id, identity.scope) == ("user-1", "user-1")


def test_a_credential_token_type_marks_an_agent():
    assert authenticate(user_id="user-1", token_type="credential").agent is True
