"""The extra wired into a whole domain: conformance test 12 (R6d, R30b) against mdrag's API, and the R32 mirror
through the real outbox, including a restart-style replay with no duplicate Annotations."""

from __future__ import annotations

import pytest
from pydantic import Field

from domain_state.citations import CITATION_MIRROR_TOPIC, CitedItem, citation_mirror, quotation_in_source
from domain_state.definition import Domain
from domain_state.errors import GuardFailedError, RefBrokenError
from domain_state.mdrag import (
    CitationMirrorHandler,
    InMemoryDeadLetters,
    InMemoryMirrorLedger,
    MdragClient,
    MdragCredential,
    MdragSourceResolver,
    MirrorCaller,
)
from domain_state.mdrag.errors import MdragUnavailableError
from domain_state.model import Aggregate
from domain_state.ports import AllowAllAuthorizer
from domain_state.service import DomainService
from domain_state.stores.memory import InMemoryStore
from tests.conftest import AGENT, OWNER, ctx
from tests.mdrag.fake_mdrag import APP_CREDENTIAL, READER_TOKEN, FakeMdrag

TEXT = "Tile adhesive needs 24 hours to cure before grouting."
CREDENTIAL = MdragCredential(bearer=READER_TOKEN, app_credential=APP_CREDENTIAL)


class Finding(CitedItem):
    title: str


class Hunt(Aggregate):
    title: str
    findings: list[Finding] = Field(default_factory=list)


async def credential_for(_ctx) -> MdragCredential:
    return CREDENTIAL


def build(clock, fake: FakeMdrag) -> DomainService:
    client = MdragClient(fake.client())
    domain = Domain("hunting", roles=["owner", "agent:author"])
    hunts = domain.aggregate(Hunt, name="hunt")
    hunts.item_hook(quotation_in_source(MdragSourceResolver(client, credential_for), collection="findings"))
    hunts.outbox_producer(citation_mirror("findings"))

    async def caller(_entry) -> MirrorCaller:
        return MirrorCaller(credential=CREDENTIAL, principal_id="p_agent1")

    mirror = CitationMirrorHandler(
        client,
        kind="research.citation",
        collection_id="col-mirror",
        caller=caller,
        annotator_version="r1",
        ledger=InMemoryMirrorLedger(),
        dead_letters=InMemoryDeadLetters(),
    )
    return DomainService(
        domain, InMemoryStore(), AllowAllAuthorizer(), clock=clock, outbox_handlers={CITATION_MIRROR_TOPIC: mirror}
    )


def cite(document_id: str, quotation: str = "needs 24 hours to cure") -> dict:
    return {"document_id": document_id, "collection_id": "col-1", "quotation": quotation}


async def _hunt(service) -> str:
    return (await service.create("hunt", {"title": "H"}, ctx())).aggregate_id


async def _finding(service, hunt, *citations):
    result = await service.create_item(
        "hunt", hunt, "findings", {"title": "t", "citations": list(citations)}, ctx(AGENT)
    )
    return result.changed[0].id, result


async def _status(service, hunt, item_id) -> str:
    return (await service.get_item("hunt", hunt, "findings", item_id, OWNER)).item["citation_status"]


async def test_conformance_12_a_quotation_not_in_its_source_is_refused(clock, fake):
    doc = fake.add_document(TEXT)
    service = build(clock, fake)
    hunt = await _hunt(service)
    with pytest.raises(GuardFailedError) as err:
        await _finding(service, hunt, cite(doc, "needs 48 hours"))
    assert err.value.guard == "quotation_not_in_source"
    with pytest.raises(RefBrokenError):
        await _finding(service, hunt, cite("f" * 24))


async def test_conformance_12_a_still_ingesting_source_is_kept_pending_and_completes(clock, fake):
    doc = fake.add_document("")  # a save stub: no text yet
    service = build(clock, fake)
    hunt = await _hunt(service)
    item_id, _ = await _finding(service, hunt, cite(doc))
    assert await _status(service, hunt, item_id) == "pending_source"
    assert fake.annotations == {}  # nothing is mirrored while pending

    fake.finish_ingest(doc, TEXT)  # ingest finished
    resolved = await MdragSourceResolver(MdragClient(fake.client()), credential_for).resolve(doc, "col-1", ctx())
    await service.complete_pending("hunt", hunt, item_id, {doc: resolved}, ctx())

    assert await _status(service, hunt, item_id) == "recorded"
    assert len(fake.live_annotations()) == 1


async def test_a_recorded_citation_is_mirrored_and_a_second_relay_adds_nothing(clock, fake):
    doc = fake.add_document(TEXT)
    service = build(clock, fake)
    hunt = await _hunt(service)
    await _finding(service, hunt, cite(doc))
    assert len(fake.live_annotations()) == 1
    await service.relay_outbox()
    assert len(fake.annotations) == 1


async def test_an_mdrag_outage_never_fails_the_write_and_the_relay_mirrors_later_without_duplicates(clock, fake):
    doc = fake.add_document(TEXT)
    service = build(clock, fake)
    hunt = await _hunt(service)
    fake.offline_for = ("/api/v1/ingest",)  # the check can read, the mirror cannot write
    item_id, result = await _finding(service, hunt, cite(doc))
    assert await _status(service, hunt, item_id) == "recorded"
    assert any("outbox delivery deferred" in w for w in result.warnings)
    assert fake.annotations == {}

    fake.offline_for = ()
    clock.advance(minutes=6)  # the deferred row is leased from its commit-time attempt
    report = await service.relay_outbox()
    assert report.failed == {} and len(fake.live_annotations()) == 1
    await service.relay_outbox()
    assert len(fake.annotations) == 1


async def test_editing_and_removing_citations_withdraws_by_citation_id_and_reordering_changes_nothing(clock, fake):
    doc = fake.add_document(TEXT)
    service = build(clock, fake)
    hunt = await _hunt(service)
    a, b = cite(doc), cite(doc, "24 hours")
    item_id, created = await _finding(service, hunt, a, b)
    assert len(fake.live_annotations()) == 2

    calls = len(fake.requests)
    r1 = await service.update_item(
        "hunt", hunt, "findings", item_id, {"citations": [b, a]}, ctx(base_version=created.version)
    )
    assert not [r for r in fake.requests[calls:] if r.url.path.startswith("/api/v1/ingest")]  # reorder: no mirror

    await service.update_item("hunt", hunt, "findings", item_id, {"citations": [b]}, ctx(base_version=r1.version))
    assert [x["annotates"][0]["quotation"] for x in fake.live_annotations()] == ["24 hours"]
    assert len(fake.annotations) == 2  # the withdrawn one is archived, not deleted


async def test_an_unreachable_mdrag_fails_the_check_not_silently_records(clock, fake):
    doc = fake.add_document(TEXT)
    service = build(clock, fake)
    hunt = await _hunt(service)
    fake.offline = True
    with pytest.raises(MdragUnavailableError):
        await _finding(service, hunt, cite(doc))
    fake.offline = False
    assert (await service.get("hunt", hunt, OWNER)).aggregate["findings"] == []
