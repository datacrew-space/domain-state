"""The local turn credential: allow, and every refusal."""

from __future__ import annotations

import logging
from datetime import timedelta

import pytest
from pydantic import SecretStr

from agent_kit.port import (
    AggregateRef,
    CredentialRefusedError,
    HmacTurnCredentials,
    RefusalReason,
    TurnCredentials,
    WeakKeyError,
)
from domain_state.types import ActorKind
from tests.conftest import OWNER, FakeClock

KEY = SecretStr("k" * 40)
AGG = AggregateRef(type="estimate", id="agg-1")


@pytest.fixture
def creds(clock: FakeClock) -> HmacTurnCredentials:
    return HmacTurnCredentials(KEY, clock, agent_id="agent-kit", agent_role="agent:author")


async def reason_of(creds: HmacTurnCredentials, token) -> RefusalReason:
    with pytest.raises(CredentialRefusedError) as err:
        await creds.verify(token, aggregate=AGG)
    return err.value.reason


async def test_a_minted_credential_verifies_to_one_user_one_run_one_aggregate(creds):
    minted = await creds.mint(OWNER, AGG, "run-1", timedelta(minutes=5))
    claims = await creds.verify(minted.token, aggregate=AGG)
    assert (claims.user_id, claims.run_id, claims.aggregate_type, claims.aggregate_id) == (
        OWNER.actor_id,
        "run-1",
        "estimate",
        "agg-1",
    )
    principal = claims.principal()
    assert principal.actor_kind is ActorKind.agent and principal.agent_run_id == "run-1"
    assert principal.actor_id == "agent-kit" and principal.role == "agent:author" and principal.ai_assisted


async def test_it_satisfies_the_port(creds):
    assert isinstance(creds, TurnCredentials)


async def test_the_token_is_hidden_from_repr_and_dumps(creds):
    minted = await creds.mint(OWNER, AGG, "run-1", timedelta(minutes=5))
    secret = minted.token.get_secret_value()
    assert secret not in repr(minted) and secret not in minted.model_dump_json()


async def test_missing_and_malformed_are_refused(creds):
    assert await reason_of(creds, None) is RefusalReason.missing
    assert await reason_of(creds, "") is RefusalReason.missing
    assert await reason_of(creds, "not-a-credential") is RefusalReason.malformed
    assert await reason_of(creds, "ak2.a.b") is RefusalReason.malformed


async def test_a_tampered_payload_or_signature_is_refused(creds):
    token = (await creds.mint(OWNER, AGG, "run-1", timedelta(minutes=5))).token.get_secret_value()
    prefix, payload, sig = token.split(".")
    other = (await creds.mint(OWNER, AGG, "run-2", timedelta(minutes=5))).token.get_secret_value().split(".")[1]
    assert await reason_of(creds, f"{prefix}.{other}.{sig}") is RefusalReason.bad_signature
    assert await reason_of(creds, f"{prefix}.{payload}.{'A' * len(sig)}") is RefusalReason.bad_signature


async def test_another_key_cannot_verify(creds, clock):
    token = (await creds.mint(OWNER, AGG, "run-1", timedelta(minutes=5))).token
    stranger = HmacTurnCredentials(SecretStr("z" * 40), clock, agent_id="agent-kit", agent_role="agent:author")
    assert await reason_of(stranger, token) is RefusalReason.bad_signature


async def test_an_expired_credential_is_refused(creds, clock):
    token = (await creds.mint(OWNER, AGG, "run-1", timedelta(minutes=5))).token
    clock.advance(minutes=4)
    await creds.verify(token, aggregate=AGG)
    clock.advance(minutes=1)
    assert await reason_of(creds, token) is RefusalReason.expired


async def test_scope_checks_name_the_aggregate_and_run(creds):
    claims = await creds.verify((await creds.mint(OWNER, AGG, "run-1", timedelta(minutes=5))).token, aggregate=AGG)
    claims.require("estimate", "agg-1", "run-1")
    with pytest.raises(CredentialRefusedError) as other_aggregate:
        claims.require("estimate", "agg-2")
    with pytest.raises(CredentialRefusedError) as other_run:
        claims.require("estimate", "agg-1", "run-2")
    assert other_aggregate.value.reason is RefusalReason.wrong_aggregate
    assert other_run.value.reason is RefusalReason.wrong_run


async def test_a_short_key_is_refused(clock):
    with pytest.raises(WeakKeyError):
        HmacTurnCredentials(SecretStr("short"), clock, agent_id="a", agent_role="agent:author")


async def test_the_token_and_key_never_reach_the_log(creds, caplog):
    minted = await creds.mint(OWNER, AGG, "run-1", timedelta(minutes=5))
    token = minted.token.get_secret_value()
    with caplog.at_level(logging.DEBUG):
        await creds.verify(token, aggregate=AGG)
        await reason_of(creds, token + "x")
    assert token not in caplog.text and KEY.get_secret_value() not in caplog.text
    assert "bad_signature" in caplog.text


@pytest.mark.parametrize(
    "token",
    ["ak1.abc.\u00e9\u00e9", "ak1.\u00e9.abc", "\u00e9", "ak1.\ud800.x", "ak1..", "ak1.a.b.c", "ak1.!!!.???"],
)
async def test_any_malformed_token_is_a_refusal_not_an_error(creds, token):
    with pytest.raises(CredentialRefusedError):
        await creds.verify(token, aggregate=AGG)


async def test_verification_is_bound_to_the_aggregate_and_run(creds):
    token = (await creds.mint(OWNER, AGG, "run-1", timedelta(minutes=5))).token
    await creds.verify(token, aggregate=AGG, run_id="run-1")
    with pytest.raises(CredentialRefusedError) as other_aggregate:
        await creds.verify(token, aggregate=AggregateRef(type="estimate", id="agg-2"))
    with pytest.raises(CredentialRefusedError) as other_run:
        await creds.verify(token, aggregate=AGG, run_id="run-2")
    assert other_aggregate.value.reason is RefusalReason.wrong_aggregate
    assert other_run.value.reason is RefusalReason.wrong_run
