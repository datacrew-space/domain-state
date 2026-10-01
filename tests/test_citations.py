"""Citations (R29-R32, R6d, D13): quoted, checked against the source, deferred while the source ingests,
completed by a hook, never dropped, and mirrored through the outbox."""

from __future__ import annotations

import pytest
from pydantic import Field, ValidationError

from domain_state.citations import (
    CITATION_MIRROR_TOPIC,
    Citation,
    CitedItem,
    FakeSourceResolver,
    NotFound,
    Pending,
    citation_id,
    citation_mirror,
    quotation_in_source,
)
from domain_state.definition import Domain
from domain_state.errors import FieldNotWritableError, GuardFailedError, RefBrokenError
from domain_state.model import Aggregate, Item
from domain_state.ports import AllowAllAuthorizer
from domain_state.service import DomainService
from domain_state.stores.memory import InMemoryStore
from tests.conftest import AGENT, OWNER, ctx

TEXT = "Tile adhesive   needs\n24 hours to cure before grouting."


class Finding(CitedItem):
    title: str


class Hunt(Aggregate):
    title: str
    findings: list[Finding] = Field(default_factory=list)


class MirrorSpy:
    def __init__(self) -> None:
        self.keys: list[str] = []
        self.actions: list[tuple[str, str]] = []

    async def handle(self, entry) -> None:
        self.keys.append(entry.key)
        self.actions.append((entry.key, entry.payload["action"]))


def build(clock, resolver: FakeSourceResolver, mirror: MirrorSpy | None = None) -> DomainService:
    domain = Domain("hunting", roles=["owner", "agent:author"])
    hunts = domain.aggregate(Hunt, name="hunt")
    hunts.item_hook(quotation_in_source(resolver, collection="findings"))
    hunts.outbox_producer(citation_mirror("findings"))
    handlers = {CITATION_MIRROR_TOPIC: mirror} if mirror is not None else None
    return DomainService(domain, InMemoryStore(), AllowAllAuthorizer(), clock=clock, outbox_handlers=handlers)


def cite(quotation: str = "needs 24 hours to cure", document_id: str = "doc-1") -> dict:
    return {"document_id": document_id, "collection_id": "col-1", "quotation": quotation, "locator": "p.2"}


async def _hunt(service) -> str:
    return (await service.create("hunt", {"title": "H"}, ctx())).aggregate_id


async def _finding(service, hunt, *citations, principal=AGENT):
    data = {"title": "cure time", "citations": list(citations)}
    result = await service.create_item("hunt", hunt, "findings", data, ctx(principal))
    return result.changed[0].id, result


async def _read(service, hunt, item_id):
    return (await service.get_item("hunt", hunt, "findings", item_id, OWNER)).item


def test_a_citation_needs_a_non_empty_quotation_and_a_polarity():
    with pytest.raises(ValidationError):
        Citation(document_id="d", collection_id="c", quotation="   ")
    with pytest.raises(ValidationError):
        Citation(document_id="d", collection_id="c", quotation="q", polarity="maybe")
    assert Citation(document_id="d", collection_id="c", quotation="q").polarity == "supports"


def test_document_uid_is_never_a_field_name():
    """R30c: the pointer at a Document is `document_id` (the Mongo _id); `document_uid` is refused by name."""
    assert "document_id" in Citation.model_fields and "document_uid" not in Citation.model_fields

    class Bad(Item):
        document_uid: str = ""

    class BadAgg(Aggregate):
        bads: list[Bad] = Field(default_factory=list)

    with pytest.raises(ValueError, match="document_uid"):
        Domain("bad", roles=["owner"]).aggregate(BadAgg, name="bad")


async def test_a_quotation_found_in_the_source_is_recorded_with_its_content_hash(clock):
    resolver = FakeSourceResolver()
    resolver.add("doc-1", "col-1", TEXT, content_hash="h1")
    service = build(clock, resolver)
    hunt = await _hunt(service)
    item_id, result = await _finding(service, hunt, cite())
    item = await _read(service, hunt, item_id)
    assert item["citation_status"] == "recorded"
    assert item["citations"][0]["content_hash"] == "h1"
    assert result.changed[0].item == item
    frames = await service.history("hunt", hunt, OWNER, item_id=item_id)
    assert frames[-1].after == item  # the log folds to the read, hash included


async def test_a_quotation_not_in_the_source_is_refused(clock):
    resolver = FakeSourceResolver()
    resolver.add("doc-1", "col-1", TEXT)
    service = build(clock, resolver)
    hunt = await _hunt(service)
    with pytest.raises(GuardFailedError) as err:
        await _finding(service, hunt, cite("needs 48 hours"))
    assert err.value.guard == "quotation_not_in_source"
    assert (await service.get("hunt", hunt, OWNER)).aggregate["findings"] == []


async def test_a_citation_to_an_unknown_document_is_refused(clock):
    service = build(clock, FakeSourceResolver())
    hunt = await _hunt(service)
    with pytest.raises(RefBrokenError):
        await _finding(service, hunt, cite(document_id="never-saved"))


async def test_a_still_ingesting_source_is_accepted_as_pending_and_completed_later(clock):
    resolver = FakeSourceResolver()
    resolver.mark_pending("doc-1", "col-1")
    service = build(clock, resolver)
    hunt = await _hunt(service)
    item_id, _ = await _finding(service, hunt, cite())
    assert (await _read(service, hunt, item_id))["citation_status"] == "pending_source"

    still = await service.complete_pending("hunt", hunt, item_id, {"doc-1": Pending()}, ctx())
    assert "pending" in " ".join(still.warnings) and still.version == 2

    ready = FakeSourceResolver.resolved(TEXT, content_hash="h2")
    done = await service.complete_pending("hunt", hunt, item_id, {"doc-1": ready}, ctx())
    item = await _read(service, hunt, item_id)
    assert done.version == 3 and item["citation_status"] == "recorded"
    assert item["citations"][0]["content_hash"] == "h2"


async def test_completion_runs_the_quotation_guard_and_keeps_the_item_on_failure(clock):
    resolver = FakeSourceResolver()
    resolver.mark_pending("doc-1", "col-1")
    service = build(clock, resolver)
    hunt = await _hunt(service)
    item_id, _ = await _finding(service, hunt, cite())
    with pytest.raises(GuardFailedError) as err:
        await service.complete_pending(
            "hunt", hunt, item_id, {"doc-1": FakeSourceResolver.resolved("other text")}, ctx()
        )
    assert err.value.guard == "quotation_not_in_source"
    assert (await _read(service, hunt, item_id))["citation_status"] == "pending_source"


async def test_not_found_after_pending_keeps_the_item_pending_with_a_warning(clock):
    resolver = FakeSourceResolver()
    resolver.mark_pending("doc-1", "col-1")
    service = build(clock, resolver)
    hunt = await _hunt(service)
    item_id, _ = await _finding(service, hunt, cite())
    result = await service.complete_pending("hunt", hunt, item_id, {"doc-1": NotFound()}, ctx())
    item = await _read(service, hunt, item_id)
    assert item["citation_status"] == "pending_source" and "not found" in item["pending_warning"]
    assert any("not found" in w for w in result.warnings)
    frames = await service.history("hunt", hunt, OWNER, item_id=item_id)
    assert frames[-1].type == "item_updated" and frames[-1].after["pending_warning"]


async def test_completion_resolves_each_document_by_id(clock):
    resolver = FakeSourceResolver()
    resolver.mark_pending("doc-1", "col-1")
    resolver.add("doc-2", "col-1", "Grout sets in an hour.")
    service = build(clock, resolver)
    hunt = await _hunt(service)
    item_id, _ = await _finding(service, hunt, cite(), cite("Grout sets", document_id="doc-2"))
    await service.complete_pending("hunt", hunt, item_id, {"doc-1": FakeSourceResolver.resolved(TEXT)}, ctx())
    assert (await _read(service, hunt, item_id))["citation_status"] == "recorded"


async def test_citation_status_is_server_owned(clock):
    resolver = FakeSourceResolver()
    resolver.mark_pending("doc-1", "col-1")
    service = build(clock, resolver)
    hunt = await _hunt(service)
    item_id, result = await _finding(service, hunt, cite())
    with pytest.raises(FieldNotWritableError):
        await service.update_item(
            "hunt", hunt, "findings", item_id, {"citation_status": "recorded"}, ctx(base_version=result.version)
        )


async def test_recorded_citations_are_mirrored_through_the_outbox(clock):
    resolver = FakeSourceResolver()
    resolver.add("doc-1", "col-1", TEXT)
    resolver.mark_pending("doc-2", "col-1")
    mirror = MirrorSpy()
    service = build(clock, resolver, mirror)
    hunt = await _hunt(service)
    recorded, _ = await _finding(service, hunt, cite(), cite("24 hours"))
    assert sorted(mirror.keys) == sorted(
        f"{hunt}:{recorded}:{citation_id(cite(q))}" for q in ("needs 24 hours to cure", "24 hours")
    )

    pending, _ = await _finding(service, hunt, cite("x", document_id="doc-2"))
    assert len(mirror.keys) == 2  # nothing mirrored while pending
    await service.complete_pending("hunt", hunt, pending, {"doc-2": FakeSourceResolver.resolved("x marks it")}, ctx())
    assert mirror.keys[-1] == f"{hunt}:{pending}:{citation_id(cite('x', document_id='doc-2'))}"


def test_citation_identity_ignores_order_locator_hash_and_whitespace():
    a, b = cite("needs 24 hours"), cite("needs   24\nhours")
    assert citation_id(a) == citation_id(b)
    assert citation_id(a) == citation_id({**a, "locator": "p.9", "content_hash": "abc"})
    assert citation_id(a) != citation_id(cite("needs 24 hours", document_id="doc-2"))
    assert citation_id(a) != citation_id({**a, "polarity": "invalidates"})


async def test_reordering_citations_is_not_a_change_and_mirrors_nothing(clock):
    resolver = FakeSourceResolver()
    resolver.add("doc-1", "col-1", TEXT)
    mirror = MirrorSpy()
    service = build(clock, resolver, mirror)
    hunt = await _hunt(service)
    item_id, result = await _finding(service, hunt, cite(), cite("24 hours"))
    sent = list(mirror.actions)
    await service.update_item(
        "hunt", hunt, "findings", item_id, {"citations": [cite("24 hours"), cite()]}, ctx(base_version=result.version)
    )
    assert mirror.actions == sent


async def test_removing_a_citation_withdraws_only_that_one_and_the_rest_keep_their_keys(clock):
    resolver = FakeSourceResolver()
    resolver.add("doc-1", "col-1", TEXT)
    mirror = MirrorSpy()
    service = build(clock, resolver, mirror)
    hunt = await _hunt(service)
    item_id, result = await _finding(service, hunt, cite(), cite("24 hours"))
    mirror.actions.clear()
    await service.update_item(
        "hunt", hunt, "findings", item_id, {"citations": [cite("24 hours")]}, ctx(base_version=result.version)
    )
    gone = f"{hunt}:{item_id}:{citation_id(cite())}"
    kept = f"{hunt}:{item_id}:{citation_id(cite('24 hours'))}"
    assert (gone, "withdraw") in mirror.actions
    assert (kept, "upsert") in mirror.actions
    assert (kept, "withdraw") not in mirror.actions


async def test_a_failing_mirror_never_fails_the_write(clock):
    class DownMirror:
        async def handle(self, entry) -> None:
            raise ConnectionError("mdrag down")

    resolver = FakeSourceResolver()
    resolver.add("doc-1", "col-1", TEXT)
    service = build(clock, resolver)
    service.outbox_handlers[CITATION_MIRROR_TOPIC] = DownMirror()
    hunt = await _hunt(service)
    item_id, result = await _finding(service, hunt, cite())
    assert (await _read(service, hunt, item_id))["citation_status"] == "recorded"
    assert any("citation_mirror" in w for w in result.warnings)


async def test_imported_citations_are_checked_and_still_logged_as_one_frame(clock):
    resolver = FakeSourceResolver()
    resolver.add("doc-1", "col-1", TEXT, content_hash="h1")
    resolver.mark_pending("doc-2", "col-1")
    service = build(clock, resolver)
    doc = {
        "id": "hunt-1",
        "title": "H",
        "findings": [
            {"id": "f1", "title": "a", "citations": [cite()]},
            {"id": "f2", "title": "b", "citations": [cite("x", document_id="doc-2")]},
        ],
    }
    await service.import_aggregate("hunt", doc, ctx())
    findings = {f["id"]: f for f in (await service.get("hunt", "hunt-1", OWNER)).aggregate["findings"]}
    assert findings["f1"]["citations"][0]["content_hash"] == "h1"
    assert findings["f2"]["citation_status"] == "pending_source"
    assert [f.type for f in await service.history("hunt", "hunt-1", OWNER)] == ["aggregate_imported"]
    with pytest.raises(GuardFailedError):
        await service.import_aggregate(
            "hunt",
            {**doc, "id": "hunt-2", "findings": [{"id": "f3", "title": "c", "citations": [cite("not in there")]}]},
            ctx(),
        )
