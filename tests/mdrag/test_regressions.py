"""Review findings on PR #12, as behaviour against a fake that matches mdrag's real routes."""

from __future__ import annotations

from domain_state.citations import Pending
from domain_state.mdrag import MdragClient, MdragSourceResolver
from tests.conftest import ctx
from tests.mdrag.test_end_to_end import TEXT, _finding, _hunt, build, cite, credential_for


def quotes(fake) -> list[str]:
    return sorted(x["annotates"][0]["quotation"] for x in fake.live_annotations())


async def test_a_stale_upsert_replayed_after_a_withdraw_does_not_bring_the_citation_back(clock, fake):
    doc = fake.add_document(TEXT)
    service = build(clock, fake)
    hunt = await _hunt(service)
    a, b = cite(doc), cite(doc, "24 hours")
    fake.offline_for = ("/api/v1/ingest",)
    item_id, created = await _finding(service, hunt, a, b)  # both upserts deferred
    fake.offline_for = ()
    await service.update_item("hunt", hunt, "findings", item_id, {"citations": [b]}, ctx(base_version=created.version))
    clock.advance(minutes=6)  # the deferred rows are leased from their commit-time attempt
    await service.relay_outbox()  # replays the stale upsert of a
    assert quotes(fake) == ["24 hours"]


async def test_re_emitting_an_upsert_does_not_revive_a_mirror_archived_by_its_sources_cascade(fake):
    from tests.mdrag.test_mirror import citation, entry, handler_for

    doc = fake.add_document(TEXT)
    handler = handler_for(fake)
    await handler.handle(entry("upsert", citation(doc)))
    fake.archive_source(doc)  # mdrag cascades the archive to the Annotations citing it (#668 AC2)
    assert fake.live_annotations() == []
    await handler.handle(entry("upsert", citation(doc), version=2))  # the producer re-emits every citation on a change
    assert fake.live_annotations() == []


async def test_a_withdraw_after_the_source_drifted_still_archives(clock, fake):
    doc = fake.add_document(TEXT)
    service = build(clock, fake)
    hunt = await _hunt(service)
    item_id, created = await _finding(service, hunt, cite(doc))
    fake.edit_source(doc, "Completely different text now.")  # a re-post would 422 on the quotation
    result = await service.update_item(
        "hunt", hunt, "findings", item_id, {"citations": []}, ctx(base_version=created.version)
    )
    assert fake.live_annotations() == [] and not any("outbox" in w for w in result.warnings)


async def test_a_document_whose_detail_has_no_chunk_count_still_resolves_from_its_passages(fake):
    doc = fake.add_document("")
    fake.set_passages(doc, [TEXT])  # real detail reports chunk_count null whatever the Document has
    got = await MdragSourceResolver(MdragClient(fake.client()), credential_for).resolve(doc, "col-1", ctx())
    assert not isinstance(got, Pending) and got.text == TEXT


async def test_the_mirror_leaves_content_hash_to_mdrag(clock, fake):
    doc = fake.add_document(TEXT)
    service = build(clock, fake)
    hunt = await _hunt(service)
    await _finding(service, hunt, cite(doc))
    (row,) = fake.live_annotations()
    assert row["annotates"][0]["content_hash"] == fake._by_id(doc)["content_hash"]  # pinned by mdrag, not by us
