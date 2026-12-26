"""`MdragClient.save_graph_set`: `PUT /api/v1/graph-facts/sets` and its refusals."""

from __future__ import annotations

import dataclasses
import json
from typing import Any

import httpx
import pytest

from domain_state.mdrag import MdragClient, MdragCredential
from domain_state.mdrag.client import GraphFactKind, ItemOutcome, SavedGraphFact
from domain_state.mdrag.errors import (
    MdragAnnotationCollectionConflictError,
    MdragContractError,
    MdragCredentialRejectedError,
    MdragExtractedSetRefusedError,
    MdragGraphPerDocumentReadersError,
    MdragGraphQuotationNotFoundError,
    MdragGraphSecretIdentifierError,
    MdragGraphSetRefusedError,
    MdragGraphSourceChangedError,
    MdragGraphSourceNotUsableError,
    MdragNotFoundError,
    MdragUnprocessableError,
)

CREDENTIAL = MdragCredential(bearer="dc_secret_bearer", app_credential="dca_secret_app")
DETAIL = "Collection 'someone-elses' holds it"
PATH = "/api/v1/graph-facts/sets"

REQUEST: dict[str, Any] = {
    "collection_id": "col-1",
    "registration_id": "reg-1",
    "workflow": "org-chart",
    "workflow_version": "1",
    "model": None,
    "source_document_uid": "src-1",
    "source_content_hash": "hash-1",
    "nodes": [
        {
            "node_key": "n1",
            "type": "Company",
            "name": "Acme",
            "summary": None,
            "properties": {},
            "supports": [{"quotation": "it says", "locator": None}],
        }
    ],
    "edges": [
        {
            "edge_key": "e1",
            "from_node_key": "n1",
            "relation": "OWNS",
            "to_node_key": "n1",
            "fact": "Acme owns itself.",
            "properties": {},
            "supports": [{"quotation": "it says", "locator": None}],
        }
    ],
}


def row(**changes: Any) -> dict[str, Any]:
    return {"kind": "node", "key": "n1", "outcome": "created", **changes}


def answer(**changes: Any) -> dict[str, Any]:
    return {"collection_id": "col-1", "source_document_uid": "src-1", "facts": [row()], **changes}


def client_answering(response: httpx.Response, seen: list[httpx.Request] | None = None) -> MdragClient:
    def handle(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        return response

    return MdragClient(httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url="http://mdrag.test"))


async def save(response: httpx.Response) -> list[SavedGraphFact]:
    return await client_answering(response).save_graph_set(CREDENTIAL, REQUEST)


async def test_the_request_is_sent_as_given_with_the_callers_bearer_and_the_app_credential():
    seen: list[httpx.Request] = []

    await client_answering(httpx.Response(200, json=answer()), seen).save_graph_set(CREDENTIAL, REQUEST)

    [sent] = seen
    assert (sent.method, sent.url.path, sent.url.query) == ("PUT", PATH, b"")
    assert json.loads(sent.content) == REQUEST
    assert sent.headers["authorization"] == "Bearer dc_secret_bearer"
    assert sent.headers["x-dc-app-credential"] == "dca_secret_app"


async def test_each_fact_comes_back_as_a_typed_row_including_one_that_was_not_sent():
    facts = [
        ("node", "same", "created"),
        ("edge", "same", "updated"),
        ("node", "n2", "unchanged"),
        ("edge", "e2", "restored"),
        ("node", "not-sent", "archived"),
    ]
    rows = [row(kind=kind, key=key, outcome=outcome) for kind, key, outcome in facts]

    saved = await save(httpx.Response(200, json=answer(facts=rows)))

    assert saved == [SavedGraphFact(GraphFactKind(k), key, ItemOutcome(o)) for k, key, o in facts]
    with pytest.raises(dataclasses.FrozenInstanceError):
        saved[0].key = "other"  # type: ignore[misc]


async def test_a_set_with_no_facts_comes_back_empty():
    assert await save(httpx.Response(200, json=answer(facts=[]))) == []


async def test_a_field_the_client_does_not_know_is_ignored():
    body = answer(facts=[row(later="x")], later="y")

    [fact] = await save(httpx.Response(200, json=body))

    assert fact.key == "n1"


def without(body: dict[str, Any], key: str) -> dict[str, Any]:
    return {k: v for k, v in body.items() if k != key}


@pytest.mark.parametrize(
    "body",
    [
        *[without(answer(), key) for key in ("collection_id", "source_document_uid", "facts")],
        answer(collection_id=1),
        answer(source_document_uid=None),
        answer(facts={}),
        answer(facts=""),
        answer(facts=None),
        answer(facts=["n1"]),
        *[answer(facts=[without(row(), key)]) for key in row()],
        *[answer(facts=[row(**{key: bad})]) for key in row() for bad in (None, 7, ["x"])],
        answer(facts=[row(kind="triple")]),
        answer(facts=[row(outcome="merged")]),
    ],
)
async def test_an_answer_without_the_documented_fields_is_a_contract_error_naming_the_route(body):
    with pytest.raises(MdragContractError) as caught:
        await save(httpx.Response(200, json=body))

    assert str(caught.value).startswith(f"PUT {PATH}: ")


@pytest.mark.parametrize("field", ["kind", "outcome"])
async def test_a_contract_error_does_not_repeat_what_mdrag_sent(field):
    with pytest.raises(MdragContractError) as caught:
        await save(httpx.Response(200, json=answer(facts=[row(**{field: DETAIL})])))

    assert DETAIL not in str(caught.value)
    assert DETAIL not in repr(caught.value)


async def test_the_extracted_set_route_still_names_its_own_path_in_a_contract_error():
    client = client_answering(httpx.Response(200, json=answer()))

    with pytest.raises(MdragContractError) as caught:
        await client.save_extracted_set(CREDENTIAL, {})

    assert str(caught.value) == "PUT /api/v1/extracted-knowledge/sets: items is missing or not a list"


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
        (409, "graph_facts_source_changed", MdragGraphSourceChangedError),
        (422, "graph_facts_quotation_not_found", MdragGraphQuotationNotFoundError),
        (422, "graph_facts_source_not_usable", MdragGraphSourceNotUsableError),
        (422, "graph_facts_document_grain", MdragGraphPerDocumentReadersError),
        (422, "graph_facts_identifier_holds_secret", MdragGraphSecretIdentifierError),
    ],
)
async def test_each_refusal_code_raises_its_own_error_that_a_retry_cannot_fix(status, code, error):
    with pytest.raises(MdragGraphSetRefusedError) as caught:
        await save(refusal(status, code))

    assert type(caught.value) is error
    assert caught.value.permanent is True  # the same request is refused again, source_changed included
    assert (caught.value.status, caught.value.error_code, caught.value.detail) == (status, code, DETAIL)
    assert str(caught.value) == f"PUT {PATH}: {status} {code}"
    assert_shows_nothing_private(caught.value)


@pytest.mark.parametrize("status", [409, 422])
@pytest.mark.parametrize(
    "response",
    [
        lambda status: refusal(status, "validation_error", [{"loc": ["body", "nodes"], "msg": DETAIL}]),
        lambda status: refusal(status, "graph_facts_something_new"),
        lambda status: refusal(status, "extracted_knowledge_source_changed"),
        lambda status: refusal(status, None),
        lambda status: httpx.Response(status, text=DETAIL),
    ],
)
async def test_any_other_409_or_422_is_the_base_graph_error_never_annotation_or_extracted(status, response):
    with pytest.raises(MdragGraphSetRefusedError) as caught:
        await save(response(status))

    assert type(caught.value) is MdragGraphSetRefusedError
    assert not isinstance(
        caught.value,
        MdragExtractedSetRefusedError | MdragAnnotationCollectionConflictError | MdragUnprocessableError,
    )
    assert caught.value.permanent is True
    assert_shows_nothing_private(caught.value)


@pytest.mark.parametrize(
    ("status", "code", "error"),
    [(401, "app_credential_required", MdragCredentialRejectedError), (404, "not_found", MdragNotFoundError)],
)
async def test_the_routes_other_refusals_stay_as_they_were(status, code, error):
    with pytest.raises(error) as caught:
        await save(refusal(status, code))

    assert type(caught.value) is error
    assert_shows_nothing_private(caught.value)


@pytest.mark.parametrize("status", [409, 422])
async def test_a_graph_code_on_the_extracted_set_route_is_still_an_extracted_set_error(status):
    client = client_answering(refusal(status, "graph_facts_source_changed"))

    with pytest.raises(MdragExtractedSetRefusedError) as caught:
        await client.save_extracted_set(CREDENTIAL, {})

    assert type(caught.value) is MdragExtractedSetRefusedError


@pytest.mark.parametrize(
    ("status", "error"), [(409, MdragAnnotationCollectionConflictError), (422, MdragUnprocessableError)]
)
async def test_an_annotation_write_is_refused_as_before(status, error):
    client = client_answering(refusal(status, "graph_facts_source_changed"))

    with pytest.raises(error) as caught:
        await client.upsert_annotation(CREDENTIAL, {})

    assert type(caught.value) is error
