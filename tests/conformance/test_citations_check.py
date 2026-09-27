"""Check 12 (R30b, R6d) against a domain that cites sources. Skipped until `domain_state.citations` exists."""

from __future__ import annotations

import uuid

import pytest
from pydantic import Field

citations = pytest.importorskip("domain_state.citations")

from domain_state.definition import Domain
from domain_state.fields import guarded
from domain_state.model import Aggregate
from domain_state.ops import OpContext
from domain_state.testing.conformance import CitationProfile, ConformanceProfile, run_conformance
from tests.conformance.apps import SYSTEM, actors, make_app

SOURCE = "Tile adhesive needs 24 hours to cure before grouting."
LATE = "Grout sets in about an hour."


class Finding(citations.CitedItem):
    title: str
    verified_by: str | None = guarded(None, roles=["owner"])


class Hunt(Aggregate):
    title: str
    findings: list[Finding] = Field(default_factory=list)


def cite(document_id: str, quotation: str) -> dict:
    return {"document_id": document_id, "collection_id": "col-1", "quotation": quotation}


def hunting_setup():
    resolver = citations.FakeSourceResolver()
    resolver.add("doc-1", "col-1", SOURCE)
    resolver.mark_pending("doc-2", "col-1")
    domain = Domain("hunting", roles=["owner", "agent:author"])
    hunts = domain.aggregate(Hunt, name="hunt")
    hunts.item_hook(citations.quotation_in_source(resolver, collection="findings"))
    app, service, identities = make_app(domain)

    async def complete(aggregate_id: str, item_id: str) -> None:
        resolver.add("doc-2", "col-1", LATE)
        ctx = OpContext(principal=SYSTEM, op_id=f"ingested:{uuid.uuid4().hex}")
        await service.complete_pending(
            "hunt", aggregate_id, item_id, {"doc-2": citations.FakeSourceResolver.resolved(LATE)}, ctx
        )

    finding = {"title": "cure time", "citations": [cite("doc-1", "needs 24 hours to cure")]}
    profile = ConformanceProfile(
        actors=actors(identities),
        aggregate_path="/hunts",
        aggregate_body={"data": {"title": "Grout"}, "scope_id": "scope-a"},
        item_collection="findings",
        item_body={"data": finding},
        guarded_field="verified_by",
        guarded_value="p-owner",
        strict_patch={"title": "cure time before grouting"},
        citation=CitationProfile(
            collection="findings",
            refused_body={"data": {"title": "wrong", "citations": [cite("doc-1", "cures in ten minutes")]}},
            pending_body={"data": {"title": "set time", "citations": [cite("doc-2", "sets in about an hour")]}},
            complete=complete,
        ),
    )
    domain.conformance = profile
    return app, domain


async def test_a_citing_domain_passes_check_12_and_the_rest():
    app, domain = hunting_setup()
    report = await run_conformance(app, domain.conformance)
    by_id = {r.id: r for r in report.results}
    assert by_id["C12"].passed, report.to_markdown()
    assert all(r.passed or r.skipped for r in report.results), report.to_markdown()


async def test_check_12_fails_when_the_quotation_guard_is_missing():
    app, domain = hunting_setup()
    domain.types["hunt"].item_hooks.clear()
    report = await run_conformance(app, domain.conformance, checks=["C12"])
    assert not report.results[0].passed and "guard_failed" in report.results[0].evidence
