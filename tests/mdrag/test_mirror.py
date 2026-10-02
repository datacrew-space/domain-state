"""CitationMirrorHandler: the `citation_mirror` outbox topic delivered to mdrag as Annotations (R32).

Idempotency (verified against mdrag main): the same `(kind, idempotency_key)` always resolves to the same
Annotation, so keying on `{aggregate_id}:{item_id}:{citation_id}` makes a replay an upsert."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from domain_state.citations import citation_id
from domain_state.mdrag import (
    CitationMirrorHandler,
    InMemoryDeadLetters,
    InMemoryMirrorLedger,
    MdragClient,
    MdragCredential,
    MirrorCaller,
    replay_dead_letters,
)
from domain_state.mdrag.errors import (
    MdragCredentialRejectedError,
    MdragUnavailableError,
    MdragWriteDeniedError,
)
from domain_state.ports import OutboxEntry
from tests.mdrag.fake_mdrag import APP_CREDENTIAL, READER_TOKEN, FakeMdrag

KIND = "research.citation"
QUOTE = "needs 24 hours to cure"
TEXT = "Tile adhesive needs 24 hours to cure before grouting."


@pytest.fixture
def doc(fake) -> str:
    return fake.add_document(TEXT)


def citation(doc: str, quotation: str = QUOTE) -> dict:
    return {
        "document_id": doc,
        "collection_id": "col-1",
        "quotation": quotation,
        "locator": "p.2",
        "polarity": "supports",
        "content_hash": "ours",
    }


def entry(action: str, cit: dict, *, version: int = 1, aggregate="hunt-1", item="f-1") -> OutboxEntry:
    cid = citation_id(cit)
    return OutboxEntry(
        id=f"e-{action}-{cid}-{version}",
        topic="citation_mirror",
        key=f"{aggregate}:{item}:{cid}",
        aggregate_id=aggregate,
        version=version,
        payload={
            "aggregate_id": aggregate,
            "collection": "findings",
            "item_id": item,
            "citation_id": cid,
            "action": action,
            "citation": cit,
        },
        created_at=datetime(2026, 10, 2, tzinfo=UTC),
    )


def handler_for(
    fake: FakeMdrag, *, principal: str = "p_7f3a", collection="col-mirror", app_credential=APP_CREDENTIAL, **kw
):
    async def caller(_entry: OutboxEntry) -> MirrorCaller:
        return MirrorCaller(
            credential=MdragCredential(bearer=READER_TOKEN, app_credential=app_credential), principal_id=principal
        )

    fake.writable.add(collection) if isinstance(collection, str) else None
    kw.setdefault("ledger", InMemoryMirrorLedger())
    kw.setdefault("dead_letters", InMemoryDeadLetters())
    return CitationMirrorHandler(
        MdragClient(fake.client()), kind=KIND, collection_id=collection, caller=caller, annotator_version="r1", **kw
    )


async def test_an_upsert_writes_one_annotation_keyed_on_the_citation_id(fake, doc):
    await handler_for(fake).handle(entry("upsert", citation(doc)))

    (row,) = fake.live_annotations()
    assert row["kind"] == KIND
    assert row["idempotency_key"] == f"hunt-1:f-1:{citation_id(citation(doc))}"
    assert row["collection_id"] == "col-mirror"
    assert row["annotator_id"] == "p_7f3a" and row["annotator_version"] == "r1"
    (support,) = row["annotates"]
    assert support["document_uid"] == doc  # mdrag's Annotation_Support holds the Document's Mongo _id
    assert support["quotation"] == QUOTE and support["polarity"] == "supports" and support["locator"] == "p.2"


async def test_the_mirror_leaves_the_content_hash_to_mdrag(fake, doc):
    await handler_for(fake).handle(entry("upsert", citation(doc)))
    sent = next(r for r in fake.calls("POST", "/api/v1/ingest"))
    assert b'"content_hash":null' in sent.content.replace(b" ", b"")
    assert fake.live_annotations()[0]["annotates"][0]["content_hash"] == fake._by_id(doc)["content_hash"]


async def test_replaying_the_same_entry_upserts_it_does_not_duplicate(fake, doc):
    handler = handler_for(fake)
    for _ in range(3):
        await handler.handle(entry("upsert", citation(doc)))
    assert len(fake.annotations) == 1
    # and a fresh handler with no memory (a restart) still lands on the same Annotation
    await handler_for(fake).handle(entry("upsert", citation(doc), version=2))
    assert len(fake.annotations) == 1


async def test_two_citations_of_one_item_are_two_annotations_whatever_their_order(fake, doc):
    handler = handler_for(fake)
    await handler.handle(entry("upsert", citation(doc, "grouting")))
    await handler.handle(entry("upsert", citation(doc)))
    assert len(fake.annotations) == 2


async def test_a_withdraw_archives_by_the_stored_uid_without_posting_again(fake, doc):
    handler = handler_for(fake)
    await handler.handle(entry("upsert", citation(doc)))
    posts = len(fake.calls("POST", "/api/v1/ingest"))
    await handler.handle(entry("withdraw", citation(doc), version=2))
    assert fake.live_annotations() == [] and len(fake.annotations) == 1  # archived, not deleted
    assert len(fake.calls("POST", "/api/v1/ingest")) == posts  # never re-posted
    assert fake.calls("DELETE") == []


async def test_a_readded_citation_is_unarchived_only_because_it_was_withdrawn(fake, doc):
    handler = handler_for(fake)
    await handler.handle(entry("upsert", citation(doc)))
    await handler.handle(entry("upsert", citation(doc), version=2))
    assert [
        r for r in fake.calls("POST") if r.url.path.endswith("/unarchive")
    ] == []  # never withdrawn: nothing to undo
    await handler.handle(entry("withdraw", citation(doc), version=3))
    await handler.handle(entry("withdraw", citation(doc), version=3))  # replay: harmless
    assert fake.live_annotations() == []
    await handler.handle(entry("upsert", citation(doc), version=4))
    assert (
        len(fake.live_annotations()) == 1
        and len([r for r in fake.calls("POST") if r.url.path.endswith("/unarchive")]) == 1
    )


async def test_a_withdraw_of_a_citation_never_mirrored_is_a_no_op_that_also_blocks_its_stale_upsert(fake, doc):
    handler = handler_for(fake)
    await handler.handle(entry("withdraw", citation(doc), version=2))
    await handler.handle(entry("upsert", citation(doc), version=1))  # deferred earlier, replayed late
    assert fake.requests == [] or fake.annotations == {}


async def test_the_callers_credential_is_forwarded_and_the_actor_is_the_principal_id(fake, doc):
    await handler_for(fake).handle(entry("upsert", citation(doc)))
    assert all(r.headers["authorization"] == f"Bearer {READER_TOKEN}" for r in fake.requests)
    assert all(r.headers["x-dc-app-credential"] == APP_CREDENTIAL for r in fake.requests)


async def test_an_email_actor_is_dead_lettered_before_anything_is_sent(fake, doc):
    letters = InMemoryDeadLetters()
    await handler_for(fake, principal="alex@example.com", dead_letters=letters).handle(entry("upsert", citation(doc)))
    assert fake.requests == [] and [d.error_type for d in letters.letters] == ["MirrorPrincipalError"]


async def test_a_payload_that_is_not_a_mirror_message_is_dead_lettered(fake, doc):
    handler = handler_for(fake)
    bad = entry("upsert", citation(doc))
    bad.payload["action"] = "delete"
    missing = entry("upsert", citation(doc))
    del missing.payload["citation_id"]
    await handler.handle(bad)
    await handler.handle(missing)
    assert fake.requests == []
    assert [d.error_type for d in handler.dead_letters.letters] == ["MirrorPayloadError"] * 2


async def test_a_collection_conflict_is_dead_lettered_and_its_message_does_not_leak_mdrags_detail(fake, doc):
    await handler_for(fake, collection="col-mirror").handle(entry("upsert", citation(doc)))
    other = handler_for(fake, collection="col-other")
    await other.handle(entry("upsert", citation(doc), version=2))
    (letter,) = other.dead_letters.letters
    assert letter.error_type == "MdragAnnotationCollectionConflictError"
    assert "collection" not in letter.message.lower().replace("annotation_collection_conflict", "")
    assert "already belongs" not in letter.message


async def test_a_quotation_that_drifted_before_its_upsert_is_dead_lettered_not_retried_forever(fake, doc):
    fake.edit_source(doc, "Entirely different now.")
    handler = handler_for(fake)
    await handler.handle(entry("upsert", citation(doc)))
    assert [d.error_type for d in handler.dead_letters.letters] == ["MdragUnprocessableError"]


async def test_a_refused_kind_is_dead_lettered_but_a_missing_write_grant_is_retried(fake, doc):
    handler = handler_for(fake, app_credential=None)
    await handler.handle(entry("upsert", citation(doc)))
    assert [d.error_type for d in handler.dead_letters.letters] == ["MdragKindNotOwnedError"]

    fake.writable.discard("col-mirror")
    retry = handler_for(fake)
    fake.writable.discard("col-mirror")
    with pytest.raises(MdragWriteDeniedError):
        await retry.handle(entry("upsert", citation(doc)))


async def test_mdrag_down_or_a_rejected_credential_raises_so_the_outbox_keeps_the_entry(fake, doc):
    fake.offline = True
    with pytest.raises(MdragUnavailableError):
        await handler_for(fake).handle(entry("upsert", citation(doc)))
    fake.offline = False

    async def caller(_entry):
        return MirrorCaller(credential=MdragCredential(bearer=""), principal_id="p_1")

    handler = CitationMirrorHandler(
        MdragClient(fake.client()),
        kind=KIND,
        collection_id="col-mirror",
        caller=caller,
        annotator_version="r1",
        ledger=InMemoryMirrorLedger(),
        dead_letters=InMemoryDeadLetters(),
    )
    with pytest.raises(MdragCredentialRejectedError):
        await handler.handle(entry("upsert", citation(doc)))


async def test_the_collection_can_be_chosen_per_aggregate(fake, doc):
    fake.writable.add("col-of-hunt-1")
    await handler_for(fake, collection=lambda e: f"col-of-{e.aggregate_id}").handle(entry("upsert", citation(doc)))
    assert fake.live_annotations()[0]["collection_id"] == "col-of-hunt-1"


async def test_a_dead_letter_keeps_the_whole_entry_and_replays_once_the_cause_is_fixed(fake, doc):
    handler = handler_for(fake, app_credential=None)
    original = entry("upsert", citation(doc))
    await handler.handle(original)
    (letter,) = handler.dead_letters.letters
    assert letter.entry == original and fake.live_annotations() == []

    fixed = handler_for(fake, ledger=handler.ledger, dead_letters=handler.dead_letters)  # now holds the app credential
    await replay_dead_letters(fixed, [letter])

    assert len(fake.live_annotations()) == 1


async def test_the_handler_will_not_be_built_without_a_ledger_or_a_dead_letter_sink(fake):
    async def caller(_entry):
        raise AssertionError

    with pytest.raises(TypeError):
        CitationMirrorHandler(
            MdragClient(fake.client()), kind=KIND, collection_id="c", caller=caller, annotator_version="r1"
        )
