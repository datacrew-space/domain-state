"""MdragClient's Document reads: the title they carry and the provider filter on the listing."""

from __future__ import annotations

import httpx
import pytest

from domain_state.mdrag import MdragClient, MdragCredential
from domain_state.mdrag.client import DocumentDetail, DocumentSummary
from domain_state.mdrag.errors import MdragContractError
from tests.mdrag.fake_mdrag import READER_TOKEN, FakeMdrag

CREDENTIAL = MdragCredential(bearer=READER_TOKEN)


def client_answering(body: object) -> MdragClient:
    transport = httpx.MockTransport(lambda _request: httpx.Response(200, json=body))
    return MdragClient(httpx.AsyncClient(transport=transport, base_url="http://mdrag.test"))


async def test_the_listing_and_the_detail_carry_the_documents_title():
    fake = FakeMdrag()
    fake.add_document("text", uid="u1", title="Curing times")
    client = MdragClient(fake.client())

    rows, _ = await client.list_documents(CREDENTIAL, "col-1", page=1)
    detail = await client.get_document(CREDENTIAL, "u1")

    assert [r.title for r in rows] == ["Curing times"]
    assert detail.title == "Curing times"


@pytest.mark.parametrize(("sent", "expected"), [({}, None), ({"title": None}, None), ({"title": ""}, "")])
async def test_a_title_mdrag_did_not_send_is_none_and_an_empty_one_stays_empty(sent, expected):
    row = {"id": "i1", "document_uid": "u1", **sent}

    rows, _ = await client_answering({"documents": [row], "total": 1}).list_documents(CREDENTIAL, "col-1", page=1)
    detail = await client_answering(row).get_document(CREDENTIAL, "u1")

    assert rows[0].title == expected
    assert detail.title == expected


def test_both_records_can_still_be_built_without_a_title():
    assert DocumentSummary("i1", "u1").document_uid == "u1"
    assert DocumentDetail("i1", "u1", "text").content == "text"


async def test_a_provider_type_narrows_the_listing_and_its_total():
    fake = FakeMdrag()
    fake.add_document("a", uid="u-web", provider_type="web")
    fake.add_document("b", uid="u-upload", provider_type="upload")

    rows, total = await MdragClient(fake.client()).list_documents(CREDENTIAL, "col-1", page=1, provider_type="web")

    assert [r.document_uid for r in rows] == ["u-web"]
    assert total == 1
    assert fake.requests[-1].url.params["provider_type"] == "web"


async def test_without_a_provider_type_the_request_is_unchanged():
    fake = FakeMdrag()

    await MdragClient(fake.client()).list_documents(CREDENTIAL, "col-1", page=2)

    assert fake.requests[-1].url.query == (
        b"collection_id=col-1&page=2&page_size=100&include_annotations=false&sort_by=created_at&sort_order=asc"
    )


@pytest.mark.parametrize(
    "body",
    [
        {"documents": [{"document_uid": "u1", "title": "T"}], "total": 1},
        {"documents": ["u1"], "total": 1},
        {"documents": [["i1", "u1"]], "total": 1},
    ],
)
async def test_a_malformed_listing_is_a_contract_error(body):
    with pytest.raises(MdragContractError):
        await client_answering(body).list_documents(CREDENTIAL, "col-1", page=1)


async def test_a_malformed_detail_is_a_contract_error():
    with pytest.raises(MdragContractError):
        await client_answering({"document_uid": "u1", "title": "T"}).get_document(CREDENTIAL, "u1")
