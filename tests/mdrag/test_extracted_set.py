"""`MdragClient.save_extracted_set`: `PUT /api/v1/extracted-knowledge/sets` and its refusals."""

from __future__ import annotations

import dataclasses
import json
from typing import Any

import httpx
import pytest

from domain_state.mdrag import MdragClient, MdragCredential
from domain_state.mdrag.client import ItemOutcome, ReviewStatus, SavedExtractedItem
from domain_state.mdrag.errors import (
    MdragAnnotationCollectionConflictError,
    MdragContractError,
    MdragCredentialRejectedError,
    MdragExtractedIdCollisionError,
    MdragExtractedQuotationNotFoundError,
    MdragExtractedSecretIdentifierError,
    MdragExtractedSetRefusedError,
    MdragExtractedSourceChangedError,
    MdragExtractedSourceNotUsableError,
    MdragPerDocumentReadersError,
    MdragUnprocessableError,
)

CREDENTIAL = MdragCredential(bearer="dc_secret_bearer", app_credential="dca_secret_app")
DETAIL = "Collection 'someone-elses' holds it"

REQUEST: dict[str, Any] = {
    "collection_id": "col-1",
    "registration_id": "reg-1",
    "workflow": "glossary",
    "workflow_version": "1",
    "model": None,
    "source_document_uid": "src-1",
    "source_content_hash": "hash-1",
    "items": [
        {
            "item_key": "k1",
            "kind": "term",
            "title": "Curing",
            "content": "What it says.",
            "payload": {"synonyms": []},
            "supports": [{"quotation": "it says", "locator": None}],
        }
    ],
}


def row(**changes: Any) -> dict[str, Any]:
    return {"item_key": "k1", "document_id": "d1", "outcome": "created", "review_status": "proposed", **changes}


def answer(**changes: Any) -> dict[str, Any]:
    return {"collection_id": "col-1", "source_document_uid": "src-1", "items": [row()], **changes}


def client_answering(response: httpx.Response, seen: list[httpx.Request] | None = None) -> MdragClient:
    def handle(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        return response

    return MdragClient(httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url="http://mdrag.test"))


async def save(response: httpx.Response) -> list[SavedExtractedItem]:
    return await client_answering(response).save_extracted_set(CREDENTIAL, REQUEST)


async def test_the_request_is_sent_as_given_with_the_callers_bearer_and_the_app_credential():
    seen: list[httpx.Request] = []

    await client_answering(httpx.Response(200, json=answer()), seen).save_extracted_set(CREDENTIAL, REQUEST)

    [sent] = seen
    assert (sent.method, sent.url.path, sent.url.query) == ("PUT", "/api/v1/extracted-knowledge/sets", b"")
    assert json.loads(sent.content) == REQUEST
    assert sent.headers["authorization"] == "Bearer dc_secret_bearer"
    assert sent.headers["x-dc-app-credential"] == "dca_secret_app"


async def test_each_item_comes_back_as_a_typed_row_including_one_that_was_not_sent():
    outcomes = ["created", "updated", "unchanged", "restored", "archived"]
    statuses = ["proposed", "ratified", "rejected", "proposed", "ratified"]
    rows = [
        row(item_key=f"k{i}", document_id=f"d{i}", outcome=o, review_status=s)
        for i, (o, s) in enumerate(zip(outcomes, statuses, strict=True))
    ]

    saved = await save(httpx.Response(200, json=answer(items=rows)))

    assert saved == [
        SavedExtractedItem(f"k{i}", f"d{i}", ItemOutcome(o), ReviewStatus(s))
        for i, (o, s) in enumerate(zip(outcomes, statuses, strict=True))
    ]
    with pytest.raises(dataclasses.FrozenInstanceError):
        saved[0].item_key = "other"  # type: ignore[misc]


async def test_a_set_with_no_items_comes_back_empty():
    assert await save(httpx.Response(200, json=answer(items=[]))) == []


async def test_a_field_the_client_does_not_know_is_ignored():
    body = answer(items=[row(later="x")], later="y")

    [item] = await save(httpx.Response(200, json=body))

    assert item.item_key == "k1"


def without(body: dict[str, Any], key: str) -> dict[str, Any]:
    return {k: v for k, v in body.items() if k != key}


@pytest.mark.parametrize(
    "body",
    [
        *[without(answer(), key) for key in ("collection_id", "source_document_uid", "items")],
        answer(collection_id=1),
        answer(source_document_uid=None),
        answer(items={}),
        answer(items=""),
        answer(items=None),
        answer(items=["k1"]),
        *[answer(items=[without(row(), key)]) for key in row()],
        *[answer(items=[row(**{key: bad})]) for key in row() for bad in (None, 7, ["x"])],
        answer(items=[row(outcome="merged")]),
        answer(items=[row(review_status="pending")]),
    ],
)
async def test_an_answer_without_the_documented_fields_is_a_contract_error(body):
    with pytest.raises(MdragContractError):
        await save(httpx.Response(200, json=body))


async def test_a_contract_error_does_not_repeat_what_mdrag_sent():
    with pytest.raises(MdragContractError) as caught:
        await save(httpx.Response(200, json=answer(items=[row(outcome=DETAIL)])))

    assert DETAIL not in str(caught.value)
    assert DETAIL not in repr(caught.value)


def refusal(status: int, code: str | None, detail: object = DETAIL) -> httpx.Response:
    body = {"detail": detail, "trace_id": "t-1"}
    return httpx.Response(status, json=body if code is None else {**body, "error_code": code})


def assert_shows_nothing_private(error: Exception) -> None:
    for text in (str(error), repr(error)):
        for private in (DETAIL, "someone-elses", CREDENTIAL.bearer, CREDENTIAL.app_credential):
            assert private not in text


@pytest.mark.parametrize(
    ("status", "code", "error"),
    [
        (409, "extracted_knowledge_source_changed", MdragExtractedSourceChangedError),
        (422, "extracted_knowledge_quotation_not_found", MdragExtractedQuotationNotFoundError),
        (422, "extracted_knowledge_source_not_usable", MdragExtractedSourceNotUsableError),
        (422, "extracted_knowledge_document_grain", MdragPerDocumentReadersError),
        (422, "extracted_knowledge_identifier_holds_secret", MdragExtractedSecretIdentifierError),
        (409, "extracted_knowledge_id_collision", MdragExtractedIdCollisionError),
    ],
)
async def test_each_refusal_code_raises_its_own_error(status, code, error):
    with pytest.raises(MdragExtractedSetRefusedError) as caught:
        await save(refusal(status, code))

    assert type(caught.value) is error
    assert caught.value.permanent is True  # the same request is refused again, source_changed included
    assert (caught.value.status, caught.value.error_code, caught.value.detail) == (status, code, DETAIL)
    assert code in str(caught.value)
    assert_shows_nothing_private(caught.value)


@pytest.mark.parametrize("status", [409, 422])
@pytest.mark.parametrize(
    "response",
    [
        lambda status: refusal(status, "validation_error", [{"loc": ["body", "items"], "msg": DETAIL}]),
        lambda status: refusal(status, "extracted_knowledge_something_new"),
        lambda status: refusal(status, None),
        lambda status: httpx.Response(status, text=DETAIL),
    ],
)
async def test_any_other_409_or_422_from_the_route_is_not_an_annotation_error(status, response):
    with pytest.raises(MdragExtractedSetRefusedError) as caught:
        await save(response(status))

    assert type(caught.value) is MdragExtractedSetRefusedError
    assert caught.value.permanent is True
    assert_shows_nothing_private(caught.value)


async def test_the_routes_other_refusals_stay_as_they_were():
    with pytest.raises(MdragCredentialRejectedError) as caught:
        await save(refusal(401, "app_credential_required"))

    assert_shows_nothing_private(caught.value)


@pytest.mark.parametrize(
    ("status", "error"), [(409, MdragAnnotationCollectionConflictError), (422, MdragUnprocessableError)]
)
async def test_an_annotation_write_is_refused_as_before(status, error):
    client = client_answering(refusal(status, "extracted_knowledge_source_changed"))

    with pytest.raises(error) as caught:
        await client.upsert_annotation(CREDENTIAL, {})

    assert type(caught.value) is error
