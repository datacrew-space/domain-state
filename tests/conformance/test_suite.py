"""The black-box conformance suite (spec section 12) passes against conforming apps: both example domains, over
the FastAPI router, on every store."""

from __future__ import annotations

import asyncio
import importlib.util

import httpx
import pytest

from domain_state.testing.conformance import CHECKS, run_conformance
from examples import estimate_domain
from tests.conformance.apps import estimate_setup, research_setup
from tests.mongo_support import MONGO, mongo_store
from tests.postgres_support import POSTGRES, postgres_store

STORES = ["memory"] + (["sqlite"] if importlib.util.find_spec("domain_state.stores.sqlite") else []) + [POSTGRES, MONGO]
SETUPS = {"estimate": estimate_setup, "research": research_setup}


@pytest.mark.parametrize("store_kind", STORES)
@pytest.mark.parametrize("domain_name", sorted(SETUPS))
async def test_conforming_app_passes_every_applicable_check(domain_name, store_kind):
    if store_kind == "postgres":
        async with postgres_store() as pg:
            app, profile = SETUPS[domain_name](pg)
            report = await run_conformance(app, profile)
    elif store_kind == "mongo":
        async with mongo_store() as mongo:
            app, profile = SETUPS[domain_name](mongo)
            report = await run_conformance(app, profile)
    else:
        app, profile = SETUPS[domain_name](store_kind)
        report = await run_conformance(app, profile)
    failed = [r for r in report.results if not r.passed and r.skipped_reason is None]
    assert not failed, report.to_markdown()
    assert len(report.results) == len(CHECKS) == 13
    assert report.level == "L3"


async def test_checks_without_profile_input_are_skipped_with_a_reason_and_do_not_lower_the_level():
    app, profile = research_setup()
    report = await run_conformance(app, profile)
    skipped = {r.id: r.skipped_reason for r in report.results if r.skipped}
    assert skipped == {
        "C11": "profile supplies no rename_identity hook",
        "C12": "profile supplies no citation config",
    }
    assert report.level == "L3"
    markdown = report.to_markdown()
    assert markdown.startswith("# Conformance report: L3") and "| skipped | profile supplies no citation" in markdown


async def test_the_suite_runs_against_a_client_or_a_base_url_not_only_an_asgi_app():
    app, profile = estimate_setup()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://api.test") as client:
        report = await run_conformance(client, profile, checks=["C02", "C05"])
    assert [r.id for r in report.results] == ["C02", "C05"] and all(r.passed for r in report.results)
    with pytest.raises(httpx.ConnectError):
        await run_conformance("http://127.0.0.1:9", profile, checks=["C02"])


def test_a_profile_can_be_attached_to_its_domain():
    _, profile = estimate_setup()
    estimate_domain.domain.conformance = profile
    try:
        assert estimate_domain.domain.conformance.item_collection == "line_items"
    finally:
        del estimate_domain.domain.conformance


def test_a_profile_without_the_three_actors_is_refused_before_any_request():
    app, profile = estimate_setup()
    profile.actors.pop("other_scope")
    with pytest.raises(ValueError, match="other_scope"):
        asyncio.run(run_conformance(app, profile))
