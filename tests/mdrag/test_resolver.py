"""MdragSourceResolver: a citation's Document, read through mdrag's public knowledge API (R30, R30b, R6d)."""

from __future__ import annotations

import pytest

from domain_state.citations import NotFound, Pending, SourceResolver, content_hash_of
from domain_state.mdrag import MdragClient, MdragCredential, MdragSourceResolver
from domain_state.mdrag.errors import MdragCredentialRejectedError, MdragUnavailableError
from tests.mdrag.fake_mdrag import READER_TOKEN, FakeMdrag

TEXT = "Tile adhesive needs 24 hours to cure before grouting."


def resolver_for(fake: FakeMdrag) -> MdragSourceResolver:
    client = MdragClient(fake.client())
    return MdragSourceResolver(client, MdragCredential(bearer=READER_TOKEN))


async def test_a_citation_resolves_to_the_documents_text_found_by_its_mongo_id():
    fake = FakeMdrag()
    document_id = fake.add_document(TEXT)
    resolver = resolver_for(fake)

    result = await resolver.resolve(document_id, "col-1")

    assert result.kind == "resolved"
    assert result.text == TEXT
    assert result.content_hash == content_hash_of(TEXT)
    assert isinstance(resolver, SourceResolver)


async def test_the_callers_credential_is_forwarded_on_every_read():
    fake = FakeMdrag()
    document_id = fake.add_document(TEXT)
    client = MdragClient(fake.client())
    resolver = MdragSourceResolver(client, MdragCredential(bearer=READER_TOKEN, app_credential="dca_app"))

    await resolver.resolve(document_id, "col-1")

    assert fake.requests
    assert all(r.headers["authorization"] == f"Bearer {READER_TOKEN}" for r in fake.requests)
    assert all(r.headers["x-dc-app-credential"] == "dca_app" for r in fake.requests)


def test_a_credential_never_shows_in_its_repr():
    assert "dc_secret" not in repr(MdragCredential(bearer="dc_secret", app_credential="dca_secret"))


async def test_an_unknown_document_is_not_found():
    fake = FakeMdrag()
    fake.add_document(TEXT)
    assert isinstance(await resolver_for(fake).resolve("f" * 24, "col-1"), NotFound)


async def test_a_document_cited_under_the_wrong_collection_is_not_found():
    fake = FakeMdrag(readable={"col-1", "col-2"})
    document_id = fake.add_document(TEXT, collection_id="col-1")
    assert isinstance(await resolver_for(fake).resolve(document_id, "col-2"), NotFound)


async def test_a_collection_the_caller_cannot_read_is_not_found_not_forbidden():
    fake = FakeMdrag(readable=set())
    document_id = fake.add_document(TEXT, collection_id="col-1")
    assert isinstance(await resolver_for(fake).resolve(document_id, "col-1"), NotFound)


async def test_a_save_stub_with_no_content_yet_is_pending():
    fake = FakeMdrag()
    document_id = fake.add_document("")
    assert isinstance(await resolver_for(fake).resolve(document_id, "col-1"), Pending)


async def test_a_document_with_no_content_field_but_passages_resolves_from_its_passages():
    fake = FakeMdrag()
    document_id = fake.add_document("", chunks=2)
    uid = next(iter(fake.docs))
    fake.docs[uid]["passages"] = ["Tile adhesive needs", "24 hours to cure."]

    result = await resolver_for(fake).resolve(document_id, "col-1")

    assert result.kind == "resolved"
    assert result.text == "Tile adhesive needs\n\n24 hours to cure."


async def test_a_document_on_a_later_page_of_the_collection_is_found():
    fake = FakeMdrag(page_size_cap=2)
    ids = [fake.add_document(f"doc {i}") for i in range(5)]
    result = await resolver_for(fake).resolve(ids[4], "col-1")
    assert result.kind == "resolved" and result.text == "doc 4"


async def test_mdrag_down_raises_a_named_error_instead_of_recording_an_unchecked_quotation():
    fake = FakeMdrag()
    document_id = fake.add_document(TEXT)
    fake.offline = True
    with pytest.raises(MdragUnavailableError):
        await resolver_for(fake).resolve(document_id, "col-1")


async def test_mdrag_5xx_is_unavailable_and_a_rejected_credential_is_its_own_error():
    fake = FakeMdrag()
    document_id = fake.add_document(TEXT)
    fake.fail_with = 503
    with pytest.raises(MdragUnavailableError):
        await resolver_for(fake).resolve(document_id, "col-1")

    fake.fail_with = None
    resolver = MdragSourceResolver(MdragClient(fake.client()), MdragCredential(bearer=""))
    with pytest.raises(MdragCredentialRejectedError) as raised:
        await resolver.resolve(document_id, "col-1")
    assert raised.value.status == 401 and raised.value.error_code == "authentication_required"
    assert raised.value.trace_id == "t-1"
