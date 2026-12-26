"""A thin async client over the slice of mdrag's public knowledge API the extra needs.

Only documented routes are called: read Documents and Passages, write and archive Annotations, save a set of
Extracted knowledge or of graph facts. Every call carries the caller's credential (`MdragCredential`); the client holds none of its own,
so a credential is never shared between callers.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

import httpx

from domain_state.mdrag.errors import (
    EXTRACTED_SET_ERRORS,
    GRAPH_SET_ERRORS,
    PERMANENT_KIND_CODES,
    MdragAnnotationCollectionConflictError,
    MdragCollectionAccessDeniedError,
    MdragContractError,
    MdragCredentialRejectedError,
    MdragExtractedSetRefusedError,
    MdragGraphSetRefusedError,
    MdragKindNotOwnedError,
    MdragKindRefusedError,
    MdragNotFoundError,
    MdragRefusedError,
    MdragUnavailableError,
    MdragUnprocessableError,
    MdragWriteDeniedError,
)

APP_CREDENTIAL_HEADER = "X-DC-App-Credential"
LIST_PAGE_SIZE = 100
EXTRACTED_SETS_PATH = "/api/v1/extracted-knowledge/sets"
GRAPH_SETS_PATH = "/api/v1/graph-facts/sets"
# The routes that save a set whole or not at all: per path, the error for each 409/422 code and for any other.
_SET_REFUSALS: Mapping[str, tuple[Mapping[str, type[MdragRefusedError]], type[MdragRefusedError]]] = {
    EXTRACTED_SETS_PATH: (EXTRACTED_SET_ERRORS, MdragExtractedSetRefusedError),
    GRAPH_SETS_PATH: (GRAPH_SET_ERRORS, MdragGraphSetRefusedError),
}


@dataclass(frozen=True)
class MdragCredential:
    """What a request to mdrag is made as: the caller's own token (forwarded, never swapped for a service
    identity) and, for an app that owns a Kind, the app credential beside it. `repr` shows neither."""

    bearer: str = field(repr=False)
    app_credential: str | None = field(default=None, repr=False)

    def headers(self) -> dict[str, str]:
        headers = {"Authorization": f"Bearer {self.bearer}"}
        if self.app_credential:
            headers[APP_CREDENTIAL_HEADER] = self.app_credential
        return headers


@dataclass(frozen=True)
class DocumentSummary:
    id: str
    document_uid: str
    title: str | None = None  # as mdrag sent it; None when the body carried none


@dataclass(frozen=True)
class DocumentDetail:
    id: str
    document_uid: str
    content: str
    title: str | None = None  # as for DocumentSummary; mdrag sends "" for a deleted or purged Document


class ItemOutcome(StrEnum):
    """What one save of a set did to one item."""

    CREATED = "created"
    UPDATED = "updated"
    UNCHANGED = "unchanged"
    RESTORED = "restored"
    ARCHIVED = "archived"


class ReviewStatus(StrEnum):
    """Whether a custodian has accepted that the source says this. mdrag sets it."""

    PROPOSED = "proposed"
    RATIFIED = "ratified"
    REJECTED = "rejected"


@dataclass(frozen=True)
class SavedExtractedItem:
    item_key: str
    document_id: str  # the stable id of the item's own Document
    outcome: ItemOutcome
    review_status: ReviewStatus


class GraphFactKind(StrEnum):
    """Which of the two a graph fact is."""

    NODE = "node"
    EDGE = "edge"


@dataclass(frozen=True)
class SavedGraphFact:
    """What one save did to the source Document's version of a node or edge. A node and an edge may share a key."""

    kind: GraphFactKind
    key: str  # its `node_key` or `edge_key`
    outcome: ItemOutcome


class MdragClient:
    """Owns the HTTP session. Pass an `httpx.AsyncClient` with `base_url` set (and any timeout/transport you
    want); the caller owns its lifetime."""

    def __init__(self, http: httpx.AsyncClient) -> None:
        self._http = http

    async def list_documents(
        self, credential: MdragCredential, collection_id: str, *, page: int, provider_type: str | None = None
    ) -> tuple[list[DocumentSummary], int]:
        """One page of a Collection's Documents (archived and deleted ones are not listed) and the total.
        `provider_type` narrows both to one origin (`web`, `upload`, ...)."""
        params: dict[str, Any] = {
            "collection_id": collection_id,
            "page": page,
            "page_size": LIST_PAGE_SIZE,
            # Source Documents only, oldest first: a Document edited or added mid-scan cannot shift a page
            # past the one being looked for. Replaces a read by `_id`, which mdrag lacks (mdrag#1923).
            "include_annotations": "false",
            "sort_by": "created_at",
            "sort_order": "asc",
        }
        if provider_type is not None:
            params["provider_type"] = provider_type
        body = await self._request("GET", "/api/v1/documents", credential, params=params)
        try:
            rows = [DocumentSummary(r["id"], r["document_uid"], r.get("title")) for r in body["documents"]]
            return rows, int(body["total"])
        except (KeyError, TypeError) as exc:
            raise MdragContractError(f"GET /documents: unexpected body ({exc!r})") from exc

    async def get_document(self, credential: MdragCredential, document_uid: str) -> DocumentDetail:
        body = await self._request("GET", f"/api/v1/documents/{document_uid}", credential)
        try:
            return DocumentDetail(body["id"], body["document_uid"], body.get("content") or "", body.get("title"))
        except (KeyError, TypeError) as exc:
            raise MdragContractError(f"GET /documents/{{uid}}: unexpected body ({exc!r})") from exc

    async def get_passages(self, credential: MdragCredential, document_uid: str) -> list[str]:
        body = await self._request("GET", f"/api/v1/documents/{document_uid}/passages", credential)
        try:
            return [p["content"] for p in sorted(body["passages"], key=lambda p: p["chunk_index"])]
        except (KeyError, TypeError) as exc:
            raise MdragContractError(f"GET /documents/{{uid}}/passages: unexpected body ({exc!r})") from exc

    async def upsert_annotation(self, credential: MdragCredential, request: dict[str, Any]) -> str:
        """`POST /ingest/annotation`. With an `idempotency_key` mdrag upserts the one Annotation that
        `(kind, idempotency_key)` names. Returns its `document_uid`."""
        body = await self._request("POST", "/api/v1/ingest/annotation", credential, json=request)
        uid = body.get("document_uid")
        if not isinstance(uid, str) or not uid:
            raise MdragContractError("POST /ingest/annotation: no document_uid in the response")
        return uid

    async def save_extracted_set(
        self, credential: MdragCredential, request: dict[str, Any]
    ) -> list[SavedExtractedItem]:
        """`PUT /extracted-knowledge/sets`: replace everything one registration and Workflow found in one source
        Document. The set is saved whole or not at all. Returns a row for every item sent and for every item this
        save took the source away from. mdrag takes the app from `credential.app_credential`, so it is required."""
        body = await self._request("PUT", EXTRACTED_SETS_PATH, credential, json=request)
        return [_saved_item(item) for item in _set_rows(EXTRACTED_SETS_PATH, body, "items")]

    async def save_graph_set(self, credential: MdragCredential, request: dict[str, Any]) -> list[SavedGraphFact]:
        """`PUT /graph-facts/sets`: replace every node and edge one registration and Workflow found in one source
        Document. The set is saved whole or not at all. Returns a row for every node and edge sent and for every one
        this save archived. mdrag takes the app from `credential.app_credential`, so it is required."""
        body = await self._request("PUT", GRAPH_SETS_PATH, credential, json=request)
        return [_saved_fact(fact) for fact in _set_rows(GRAPH_SETS_PATH, body, "facts")]

    async def set_archived(self, credential: MdragCredential, document_uid: str, *, archived: bool) -> None:
        """Archive (hidden from search, history kept, reversible) or unarchive a Document."""
        verb = "archive" if archived else "unarchive"
        await self._request("POST", f"/api/v1/documents/{document_uid}/{verb}", credential)

    async def _request(
        self,
        method: str,
        path: str,
        credential: MdragCredential,
        *,
        params: dict[str, Any] | None = None,
        json: Any = None,
    ) -> dict[str, Any]:
        try:
            response = await self._http.request(method, path, headers=credential.headers(), params=params, json=json)
        except httpx.HTTPError as exc:
            raise MdragUnavailableError(f"{method} {path}: mdrag unreachable ({type(exc).__name__})") from exc
        if response.status_code >= 500:
            raise MdragUnavailableError(f"{method} {path}: mdrag answered {response.status_code}")
        if response.status_code >= 400:
            raise _refusal(method, path, response)
        try:
            body = response.json()
        except ValueError as exc:
            raise MdragContractError(f"{method} {path}: {response.status_code} with a non-JSON body") from exc
        if not isinstance(body, dict):
            raise MdragContractError(f"{method} {path}: expected a JSON object")
        return body


def _set_string(path: str, body: dict[str, Any], name: str) -> str:
    """A documented string field of a saved set. The error names the field, never what mdrag sent."""
    value = body.get(name)
    if not isinstance(value, str) or not value:
        raise MdragContractError(f"PUT {path}: {name} is missing or not a string")
    return value


def _set_rows(path: str, body: dict[str, Any], name: str) -> list[dict[str, Any]]:
    """The rows of a saved set, after checking the fields every saved set carries."""
    _set_string(path, body, "collection_id")
    _set_string(path, body, "source_document_uid")
    rows = body.get(name)
    if not isinstance(rows, list):
        raise MdragContractError(f"PUT {path}: {name} is missing or not a list")
    if not all(isinstance(row, dict) for row in rows):
        raise MdragContractError(f"PUT {path}: a row of {name} is not an object")
    return rows


def _saved_item(item: dict[str, Any]) -> SavedExtractedItem:
    path = EXTRACTED_SETS_PATH
    outcome, review_status = _set_string(path, item, "outcome"), _set_string(path, item, "review_status")
    if outcome not in ItemOutcome or review_status not in ReviewStatus:
        raise MdragContractError(f"PUT {path}: unknown outcome or review_status")
    return SavedExtractedItem(
        _set_string(path, item, "item_key"),
        _set_string(path, item, "document_id"),
        ItemOutcome(outcome),
        ReviewStatus(review_status),
    )


def _saved_fact(fact: dict[str, Any]) -> SavedGraphFact:
    path = GRAPH_SETS_PATH
    kind, outcome = _set_string(path, fact, "kind"), _set_string(path, fact, "outcome")
    if kind not in GraphFactKind or outcome not in ItemOutcome:
        raise MdragContractError(f"PUT {path}: unknown kind or outcome")
    return SavedGraphFact(GraphFactKind(kind), _set_string(path, fact, "key"), ItemOutcome(outcome))


def _refusal(method: str, path: str, response: httpx.Response) -> MdragRefusedError:
    try:
        envelope = response.json()
    except ValueError:
        envelope = {}
    envelope = envelope if isinstance(envelope, dict) else {}
    detail = envelope.get("detail")
    detail = detail if isinstance(detail, str) else str(detail or response.text[:200])
    status = response.status_code
    facts = {
        "status": status,
        "error_code": envelope.get("error_code"),
        "detail": detail,
        "trace_id": envelope.get("trace_id"),
    }
    code = facts["error_code"] or ""
    message = f"{method} {path}: {status} {code}".strip()  # never the detail: it can name another Collection
    if status == 404:
        return MdragNotFoundError(message, **facts)
    if path in _SET_REFUSALS and status in (409, 422):  # nothing here is about an Annotation
        errors, other = _SET_REFUSALS[path]
        return errors.get(code, other)(message, **facts)
    if status == 409:
        return MdragAnnotationCollectionConflictError(message, **facts)
    if status == 422:
        return MdragUnprocessableError(message, **facts)
    if status == 403 and code.startswith(("owned_kind", "app_")):
        cls = MdragKindNotOwnedError if code in PERMANENT_KIND_CODES else MdragKindRefusedError
        return cls(message, **facts)
    if status == 403 and method == "GET":  # mdrag's read gates answer a bare 403: not readable
        return MdragCollectionAccessDeniedError(message, **facts)
    if status == 403 and not code:  # the write gate, likewise bare
        return MdragWriteDeniedError(message, **facts)
    if status in (401, 403):
        return MdragCredentialRejectedError(message, **facts)
    return MdragRefusedError(message, **facts)
