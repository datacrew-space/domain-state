"""A stand-in for mdrag's public knowledge API, served to the client through `httpx.MockTransport`.

It implements only the routes the extra calls, with the shapes and rules read from mdrag main
(661cbf18 / 6d50c2ba): Documents are read by `document_uid` (never by Mongo `_id`), a Collection the caller cannot
read answers 403, `POST /ingest/annotation` mints `annotation://{kind}/{idempotency_key}` -> `uuid5(url)` and
upserts, refuses to move an existing Annotation to another Collection (409), and `archive` hides it.
"""

from __future__ import annotations

import json
from typing import Any
from uuid import NAMESPACE_URL, uuid5

import httpx

READER_TOKEN = "dc_reader"
APP_CREDENTIAL = "dca_app"


class FakeMdrag:
    def __init__(self, *, readable: set[str] | None = None, page_size_cap: int = 100) -> None:
        self.docs: dict[str, dict[str, Any]] = {}  # document_uid -> row
        self.annotations: dict[str, dict[str, Any]] = {}  # document_uid -> row
        self.readable = readable if readable is not None else {"col-1"}
        self.page_size_cap = page_size_cap
        self.requests: list[httpx.Request] = []
        self.fail_with: int | None = None
        self.offline = False
        self.offline_for: tuple[str, ...] = ()  # path prefixes that are unreachable
        self._next_id = 0

    # -- seeding ---------------------------------------------------------------------------------

    def add_document(
        self, text: str, *, collection_id: str = "col-1", uid: str | None = None, chunks: int | None = None
    ) -> str:
        """Add a Document; returns its Mongo `_id` (what a citation's `document_id` holds)."""
        self._next_id += 1
        mongo_id = f"{self._next_id:024x}"
        uid = uid or f"uid-{mongo_id[-4:]}"
        self.docs[uid] = {
            "id": mongo_id,
            "document_uid": uid,
            "title": "T",
            "collection_id": collection_id,
            "content": text,
            "chunk_count": chunks if chunks is not None else (1 if text else 0),
            "passages": [text] if text else [],
        }
        return mongo_id

    # -- transport -------------------------------------------------------------------------------

    def client(self, **kwargs: Any) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self._handle), base_url="http://mdrag.test", **kwargs)

    def calls(self, method: str, path_prefix: str = "") -> list[httpx.Request]:
        return [r for r in self.requests if r.method == method and r.url.path.startswith(path_prefix)]

    async def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.offline or request.url.path.startswith(self.offline_for):
            raise httpx.ConnectError("mdrag unreachable", request=request)
        if self.fail_with is not None:
            return _error(self.fail_with, "upstream_error", "boom")
        if not request.headers.get("authorization", "").removeprefix("Bearer").strip():
            return _error(401, "authentication_required", "no credential")
        path = request.url.path
        if request.method == "GET" and path == "/api/v1/documents":
            return self._list(request)
        if request.method == "GET" and path.endswith("/passages"):
            return self._passages(path.split("/")[-2])
        if request.method == "GET" and path.startswith("/api/v1/documents/"):
            return self._detail(path.rsplit("/", 1)[-1])
        if request.method == "POST" and path == "/api/v1/ingest/annotation":
            return self._ingest_annotation(json.loads(request.content))
        if request.method == "POST" and path.endswith(("/archive", "/unarchive")):
            return self._set_archived(path.split("/")[-2], archived=path.endswith("/archive"))
        return _error(404, "route_not_found", path)

    # -- routes ----------------------------------------------------------------------------------

    def _list(self, request: httpx.Request) -> httpx.Response:
        q = request.url.params
        collection_id = q.get("collection_id")
        if collection_id not in self.readable:
            return _error(403, "collection_access_denied", "Collection access denied")
        page, size = int(q.get("page", "1")), min(int(q.get("page_size", "20")), self.page_size_cap)
        rows = [d for d in self.docs.values() if d["collection_id"] == collection_id]
        window = rows[(page - 1) * size : page * size]
        summaries = [{k: d[k] for k in ("id", "document_uid", "title", "chunk_count")} for d in window]
        return httpx.Response(200, json={"documents": summaries, "total": len(rows), "page": page, "page_size": size})

    def _detail(self, uid: str) -> httpx.Response:
        doc = self.docs.get(uid)
        if doc is None:
            return _error(404, "document_not_found", "Document not found")
        if doc["collection_id"] not in self.readable:
            return _error(403, "collection_access_denied", "Collection access denied")
        return httpx.Response(200, json={k: v for k, v in doc.items() if k != "passages"})

    def _passages(self, uid: str) -> httpx.Response:
        doc = self.docs.get(uid)
        if doc is None:
            return _error(404, "document_not_found", "Document not found")
        if doc["collection_id"] not in self.readable:
            return _error(403, "collection_access_denied", "Collection access denied")
        items = [{"chunk_index": i, "content": c} for i, c in enumerate(doc["passages"])]
        return httpx.Response(200, json={"document_uid": uid, "passages": items, "total": len(items)})

    def _ingest_annotation(self, body: dict[str, Any]) -> httpx.Response:
        key = body.get("idempotency_key")
        source_url = f"annotation://{body['kind']}/{key}" if key else f"annotation://{body['kind']}/random"
        uid = str(uuid5(NAMESPACE_URL, source_url))
        existing = self.annotations.get(uid)
        if existing and existing["collection_id"] != body["collection_id"]:
            return _error(409, "annotation_collection_conflict", f"Annotation {uid} already belongs to another one")
        row = {
            **body,
            "document_uid": uid,
            "source_url": source_url,
            "archived": existing["archived"] if existing else False,
        }
        self.annotations[uid] = row
        return httpx.Response(
            200,
            json={
                "status": "created",
                "document_uid": uid,
                "source_url": source_url,
                "kind": body["kind"],
                "annotates": body["annotates"],
                "provenance": body["provenance"],
            },
        )

    def _set_archived(self, uid: str, *, archived: bool) -> httpx.Response:
        row = self.annotations.get(uid)
        if row is None:
            return _error(404, "document_not_found", "Document not found")
        row["archived"] = archived
        return httpx.Response(200, json={"document_uid": uid, "archived": archived})

    # -- what a reader of the KB would see ---------------------------------------------------------

    def live_annotations(self) -> list[dict[str, Any]]:
        return [a for a in self.annotations.values() if not a["archived"]]


def _error(status: int, code: str, detail: str) -> httpx.Response:
    return httpx.Response(status, json={"detail": detail, "error_code": code, "trace_id": "t-1"})
