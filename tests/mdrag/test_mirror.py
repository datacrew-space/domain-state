"""CitationMirrorHandler: the `citation_mirror` outbox topic delivered to mdrag as Annotations (R32).

Idempotency (verified against mdrag main): the same `(kind, idempotency_key)` always resolves to the same
Annotation, so keying on `{aggregate_id}:{item_id}:{citation_id}` makes a replay an upsert."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from domain_state.citations import citation_id
from domain_state.mdrag import CitationMirrorHandler, MdragClient, MdragCredential, MirrorCaller
from domain_state.mdrag.errors import (
    MdragAnnotationCollectionConflictError,
    MdragUnavailableError,
    MirrorPayloadError,
    MirrorPrincipalError,
)
from domain_state.ports import OutboxEntry
from tests.mdrag.fake_mdrag import APP_CREDENTIAL, READER_TOKEN, FakeMdrag

KIND = "research.citation"
CITATION = {
    "document_id": "a" * 24,
    "collection_id": "col-1",
    "quotation": "needs 24 hours to cure",
    "locator": "p.2",
    "polarity": "supports",
    "content_hash": "h1",
}


def entry(action: str = "upsert", citation: dict | None = None, *, aggregate="hunt-1", item="f-1") -> OutboxEntry:
    citation = citation or CITATION
    cid = citation_id(citation)
    return OutboxEntry(
        id=f"e-{action}-{cid}",
        topic="citation_mirror",
        key=f"{aggregate}:{item}:{cid}",
        aggregate_id=aggregate,
        version=1,
        payload={
            "aggregate_id": aggregate,
            "collection": "findings",
            "item_id": item,
            "citation_id": cid,
            "action": action,
            "citation": citation,
        },
        created_at=datetime(2026, 10, 2, tzinfo=UTC),
    )


def handler_for(fake: FakeMdrag, *, principal: str = "p_7f3a", collection="col-mirror", **kw) -> CitationMirrorHandler:
    async def caller(_entry: OutboxEntry) -> MirrorCaller:
        return MirrorCaller(
            credential=MdragCredential(bearer=READER_TOKEN, app_credential=APP_CREDENTIAL), principal_id=principal
        )

    fake.readable.add("col-mirror")
    return CitationMirrorHandler(
        MdragClient(fake.client()), kind=KIND, collection_id=collection, caller=caller, annotator_version="r1", **kw
    )


async def test_an_upsert_writes_one_annotation_keyed_on_the_citation_id():
    fake = FakeMdrag()
    await handler_for(fake).handle(entry())

    (row,) = fake.live_annotations()
    assert row["kind"] == KIND
    assert row["idempotency_key"] == f"hunt-1:f-1:{citation_id(CITATION)}"
    assert row["collection_id"] == "col-mirror"
    assert row["annotator_id"] == "p_7f3a" and row["annotator_version"] == "r1"
    (support,) = row["annotates"]
    assert support["document_uid"] == "a" * 24  # mdrag's Annotation_Support holds the Document's Mongo _id
    assert support["quotation"] == "needs 24 hours to cure"
    assert support["polarity"] == "supports" and support["locator"] == "p.2" and support["content_hash"] == "h1"


async def test_replaying_the_same_entry_upserts_it_does_not_duplicate():
    fake = FakeMdrag()
    handler = handler_for(fake)
    for _ in range(3):
        await handler.handle(entry())
    assert len(fake.annotations) == 1


async def test_two_citations_of_one_item_are_two_annotations_whatever_their_order():
    fake = FakeMdrag()
    other = {**CITATION, "quotation": "grout after a day"}
    handler = handler_for(fake)
    await handler.handle(entry(citation=other))
    await handler.handle(entry())
    assert len(fake.annotations) == 2


async def test_a_withdraw_archives_the_annotation_so_it_leaves_search_but_keeps_its_history():
    fake = FakeMdrag()
    handler = handler_for(fake)
    await handler.handle(entry())
    await handler.handle(entry("withdraw"))
    assert fake.live_annotations() == []
    assert len(fake.annotations) == 1  # archived, not deleted
    assert fake.calls("DELETE") == []


async def test_withdrawing_twice_is_harmless_and_a_readded_citation_is_live_again():
    fake = FakeMdrag()
    handler = handler_for(fake)
    await handler.handle(entry())
    await handler.handle(entry("withdraw"))
    await handler.handle(entry("withdraw"))
    assert fake.live_annotations() == []
    await handler.handle(entry())
    assert len(fake.live_annotations()) == 1


async def test_the_callers_credential_is_forwarded_and_the_actor_is_the_principal_id():
    fake = FakeMdrag()
    await handler_for(fake).handle(entry())
    assert all(r.headers["authorization"] == f"Bearer {READER_TOKEN}" for r in fake.requests)
    assert all(r.headers["x-dc-app-credential"] == APP_CREDENTIAL for r in fake.requests)


async def test_an_email_is_refused_as_the_actor_before_anything_is_sent():
    fake = FakeMdrag()
    with pytest.raises(MirrorPrincipalError):
        await handler_for(fake, principal="alex@example.com").handle(entry())
    assert fake.requests == []


async def test_a_collection_conflict_is_a_named_error():
    fake = FakeMdrag()
    await handler_for(fake, collection="col-mirror").handle(entry())
    fake.readable.add("col-other")
    with pytest.raises(MdragAnnotationCollectionConflictError) as raised:
        await handler_for(fake, collection="col-other").handle(entry())
    assert raised.value.status == 409


async def test_mdrag_down_raises_so_the_outbox_keeps_the_entry():
    fake = FakeMdrag()
    fake.offline = True
    with pytest.raises(MdragUnavailableError):
        await handler_for(fake).handle(entry())


async def test_the_collection_can_be_chosen_per_aggregate():
    fake = FakeMdrag()
    await handler_for(fake, collection=lambda e: f"col-of-{e.aggregate_id}").handle(entry())
    assert fake.live_annotations()[0]["collection_id"] == "col-of-hunt-1"


async def test_a_payload_that_is_not_a_mirror_message_is_a_named_error():
    fake = FakeMdrag()
    bad = entry()
    bad.payload["action"] = "delete"
    with pytest.raises(MirrorPayloadError):
        await handler_for(fake).handle(bad)
    missing = entry()
    del missing.payload["citation_id"]
    with pytest.raises(MirrorPayloadError):
        await handler_for(fake).handle(missing)
    assert fake.requests == []
