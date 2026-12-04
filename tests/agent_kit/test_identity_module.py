"""The importable identity module (issue #89): the local provider through crew-auth, the registry, and the
principal dependency. The crew-auth provider has its own file."""

from __future__ import annotations

import logging
import sys

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from agent_kit.identity import (
    IdentityConfigError,
    IdentityRejectedError,
    LocalIdentity,
    LocalIssuer,
    ScopedPrincipal,
    available_providers,
    load_identity,
    principal_dependency,
)


@pytest.fixture
def local():
    provider = LocalIdentity(LocalIssuer())
    yield provider
    provider.close()


def test_a_local_token_signs_its_holder_in_with_the_subject_as_scope(local):
    identity = local.authenticate(local.issuer.mint(subject="person-a"))
    assert (identity.actor_id, identity.scope, identity.agent) == ("person-a", "person-a", False)


def test_a_tenant_claim_shares_a_scope_and_an_agent_claim_marks_an_agent(local):
    identity = local.authenticate(local.issuer.mint(subject="bot", tenant="person-a", agent=True))
    assert (identity.actor_id, identity.scope, identity.agent) == ("bot", "person-a", True)


def test_a_token_signed_by_another_issuers_key_is_refused(local):
    stranger = LocalIssuer()
    with pytest.raises(IdentityRejectedError):
        local.authenticate(stranger.mint(subject="person-a"))


def test_an_expired_token_is_refused(local):
    with pytest.raises(IdentityRejectedError):
        local.authenticate(local.issuer.mint(subject="person-a", ttl_seconds=-120))


@pytest.mark.parametrize("bad", ["", "not-a-token", "a.b.c"])
def test_garbage_is_refused(local, bad):
    with pytest.raises(IdentityRejectedError):
        local.authenticate(bad)


def test_an_email_as_subject_or_tenant_is_refused(local):
    with pytest.raises(IdentityRejectedError):
        local.authenticate(local.issuer.mint(subject="someone@example.test"))
    with pytest.raises(IdentityRejectedError):
        local.authenticate(local.issuer.mint(subject="person-a", tenant="someone@example.test"))


def test_a_token_that_is_not_an_access_token_is_refused(local):
    issuer = local.issuer
    token = issuer.sign(
        {"iss": issuer.issuer, "aud": issuer.audience, "sub": "p", "jti": "j", "exp": 4102444800},
        headers={"typ": "JWT"},
    )
    with pytest.raises(IdentityRejectedError):
        local.authenticate(token)


def test_the_local_provider_warns_at_start_that_it_is_for_development(caplog):
    with caplog.at_level(logging.WARNING, logger="agent_kit.identity.local"):
        LocalIdentity(LocalIssuer()).close()
    assert any("development" in record.getMessage() for record in caplog.records)


def test_the_providers_agent_kit_ships_are_discovered_by_entry_point():
    assert {"local", "crew-auth", "dc-auth"} <= set(available_providers())
    provider = load_identity("local")
    try:
        assert isinstance(provider, LocalIdentity)
    finally:
        provider.close()


def test_the_earlier_provider_name_selects_crew_auth():
    options = {"audience": "https://app.example.test"}
    assert type(load_identity("dc-auth", options)) is type(load_identity("crew-auth", options))


def test_no_provider_name_stops_the_start():
    with pytest.raises(IdentityConfigError) as refused:
        load_identity("")
    assert "APP_AUTH" in str(refused.value)


def test_an_unknown_provider_is_refused_and_the_installed_ones_are_listed():
    with pytest.raises(IdentityConfigError) as refused:
        load_identity("no_such_provider")
    assert "local" in str(refused.value)


def test_a_provider_whose_package_is_missing_says_what_to_install(monkeypatch):
    monkeypatch.setitem(sys.modules, "crew_auth", None)  # an import of it now fails, as if it were not installed
    monkeypatch.delitem(sys.modules, "agent_kit.identity.crew", raising=False)
    with pytest.raises(IdentityConfigError) as refused:
        load_identity("crew-auth", {"audience": "x"})
    assert "not installed" in str(refused.value)


def test_the_dependency_makes_a_scoped_principal_with_the_apps_roles(local):
    app = FastAPI()
    resolve = principal_dependency(local, person_role="owner", agent_role="agent:author")

    @app.get("/me")
    async def me(principal: ScopedPrincipal = Depends(resolve)) -> dict[str, str]:
        return {"role": principal.role, "scope": principal.scope}

    client = TestClient(app)
    person = {"Authorization": f"Bearer {local.issuer.mint(subject='p')}"}
    bot = {"Authorization": f"Bearer {local.issuer.mint(subject='b', tenant='p', agent=True)}"}
    assert client.get("/me", headers=person).json() == {"role": "owner", "scope": "p"}
    assert client.get("/me", headers=bot).json() == {"role": "agent:author", "scope": "p"}
    assert client.get("/me").status_code == 401
    assert client.get("/me", headers={"Authorization": "Bearer nope"}).status_code == 401
