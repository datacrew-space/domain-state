"""R17b over HTTP: opt-in turn routes. A turn spans several requests, so it is taken and released by
explicit calls (`POST /{ts}/{id}/turn`, `DELETE /{ts}/{id}/turn` with the `X-Turn-Token` it returned)."""

from __future__ import annotations

from datetime import timedelta

import pytest
from fastapi import FastAPI

from domain_state.fastapi import create_app
from domain_state.ports import AllowAllAuthorizer
from domain_state.service import DomainService
from examples import estimate_domain
from tests.fastapi.conftest import as_, client_for, op, principal_from_header
from tests.fastapi.test_errors import assert_envelope


@pytest.fixture
def turn_app(store, clock) -> FastAPI:
    service = DomainService(
        estimate_domain.domain, store, AllowAllAuthorizer(), clock=clock, turn_ttl=timedelta(minutes=2)
    )
    return create_app(estimate_domain.domain, service, principal_from_header, turn_routes=True)


@pytest.fixture
async def thttp(turn_app):
    async with client_for(turn_app) as client:
        yield client


@pytest.fixture
async def tid(thttp) -> str:
    return (await thttp.post("/estimates", json=op(data={"title": "Kitchen"}))).json()["aggregate_id"]


async def test_a_second_turn_while_one_is_held_is_409_turn_in_progress(thttp, tid, clock):
    agent = await thttp.post(f"/estimates/{tid}/turn", headers=as_("agent"))
    assert agent.status_code == 201, agent.text
    grant = agent.json()
    assert grant["aggregate_id"] == tid and grant["token"]
    assert grant["expires_at"].startswith((clock.now() + timedelta(minutes=2)).isoformat()[:19])

    rival = await thttp.post(f"/estimates/{tid}/turn", headers=as_("editor"))
    error = assert_envelope(rival, 409, "turn_in_progress")
    assert error["retryable"] is True

    released = await thttp.delete(f"/estimates/{tid}/turn", headers={**as_("agent"), "X-Turn-Token": grant["token"]})
    assert released.status_code == 204
    assert (await thttp.post(f"/estimates/{tid}/turn", headers=as_("editor"))).status_code == 201


async def test_releasing_with_a_token_that_does_not_hold_is_a_no_op(thttp, tid):
    grant = (await thttp.post(f"/estimates/{tid}/turn", headers=as_("agent"))).json()
    stale = await thttp.delete(f"/estimates/{tid}/turn", headers={"X-Turn-Token": "not-the-holder"})
    assert stale.status_code == 204
    assert_envelope(await thttp.post(f"/estimates/{tid}/turn"), 409, "turn_in_progress")
    assert grant["token"]


async def test_an_abandoned_turn_expires_after_the_ttl(thttp, tid, clock):
    await thttp.post(f"/estimates/{tid}/turn", headers=as_("agent"))
    clock.advance(minutes=3)
    assert (await thttp.post(f"/estimates/{tid}/turn", headers=as_("editor"))).status_code == 201


async def test_turns_do_not_gate_mutations(thttp, tid):
    """R17b: the lock complements version checks; a writer outside the turn is still only version-checked."""
    await thttp.post(f"/estimates/{tid}/turn", headers=as_("agent"))
    resp = await thttp.patch(f"/estimates/{tid}", json=op(base_version=1, patch={"title": "renamed"}))
    assert resp.status_code == 200, resp.text


async def test_a_turn_on_an_unknown_aggregate_is_404(thttp):
    assert_envelope(await thttp.post("/estimates/missing/turn"), 404, "not_found")
    assert_envelope(await thttp.delete("/estimates/missing/turn", headers={"X-Turn-Token": "t"}), 404, "not_found")


async def test_turn_routes_are_opt_in_and_documented(turn_app, http):
    assert (await http.post("/estimates/x/turn")).status_code in (404, 405)
    ops = {o["operationId"]: o for p in turn_app.openapi()["paths"].values() for o in p.values() if isinstance(o, dict)}
    assert ops["estimating_begin_turn_estimate"]["x-domain-state"]["op"] == "turn"
    assert ops["estimating_end_turn_estimate"]["x-domain-state"]["op"] == "turn"
    assert "409" in ops["estimating_begin_turn_estimate"]["responses"]
