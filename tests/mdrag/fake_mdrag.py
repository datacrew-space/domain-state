"""A stand-in for mdrag's public knowledge API, served to the client through `httpx.MockTransport`.

It implements only the routes the extra calls, matching mdrag main (6d50c2ba) where that matters to a client:

- Documents are read by `document_uid`, never by Mongo `_id`; detail `chunk_count` is always null (mdrag#1923).
- The listing includes Annotation rows, hides archived ones, honours `include_annotations`, `sort_by`,
  `sort_order` (default `updated_at` desc) and a page cap of 100.
- Reads need read access to the Collection (bare 403 otherwise); writes (ingest, archive) need write access (bare 403).
- `POST /ingest/annotation` mints `annotation://{kind}/{key}` -> `uuid5`, upserts, never touches `archived`, pins the
  cited Document's `content_hash`, and re-verifies every quotation against the cited Document's `content` only
  (`fill_citations`: 422 when absent or the Document is gone). A kind in `owned_kinds` needs `X-DC-App-Credential`
  (403 `owned_kind_not_owned`). An existing Annotation is never moved to another Collection (409).
- `archive` of a source Document cascades to the Annotations citing it (#668 AC2); `unarchive` of an Annotation
  just unarchives it.
"""

from __future__ import annotations

import json
from typing import Any
from uuid import NAMESPACE_URL, uuid5

import httpx

READER_TOKEN = "dc_reader"
APP_CREDENTIAL = "dca_app"


def _norm(text: str) -> str:
    return " ".join(text.split())


class FakeMdrag:
    def __init__(
        self,
        *,
        readable: set[str] | None = None,
        writable: set[str] | None = None,
        owned_kinds: set[str] | None = None,
        page_size_cap: int = 100,
    ) -> None:
        self.rows: dict[str, dict[str, Any]] = {}  # document_uid -> Document or Annotation row
        self.readable = readable if readable is not None else {"col-1"}
        self.writable = writable if writable is not None else {"col-mirror"}
        self.owned_kinds = owned_kinds or set()
        self.page_size_cap = page_size_cap
        self.requests: list[httpx.Request] = []
        self.fail_with: int | None = None
        self.offline = False
        self.offline_for: tuple[str, ...] = ()  # path prefixes that are unreachable
        self._next_id = 0
        self._clock = 0

    # -- seeding ---------------------------------------------------------------------------------

    def _tick(self) -> int:
        self._clock += 1
        return self._clock

    def add_document(
        self,
        text: str,
        *,
        collection_id: str = "col-1",
        uid: str | None = None,
        title: str = "T",
        provider_type: str = "upload",
    ) -> str:
        """Add a Document; returns its Mongo `_id` (what a citation's `document_id` holds)."""
        self._next_id += 1
        mongo_id = f"{self._next_id:024x}"
        uid = uid or f"uid-{mongo_id[-4:]}"
        self.rows[uid] = {
            "id": mongo_id,
            "document_uid": uid,
            "document_type": "source",
            "title": title,
            "provider_type": provider_type,
            "collection_id": collection_id,
            "content": text,
            "content_hash": f"mdrag-hash-{mongo_id[-4:]}",
            "passages": [text] if text else [],
            "archived": False,
            "updated_at": self._tick(),
        }
        return mongo_id

    def set_passages(self, document_id: str, passages: list[str]) -> None:
        self._by_id(document_id)["passages"] = passages

    def finish_ingest(self, document_id: str, text: str) -> None:
        row = self._by_id(document_id)
        row.update(content=text, passages=[text], updated_at=self._tick())

    def edit_source(self, document_id: str, text: str) -> None:
        """The source changed after it was cited (drift, R31)."""
        self.finish_ingest(document_id, text)

    def archive_source(self, document_id: str) -> None:
        self._set_archived(self._by_id(document_id)["document_uid"], archived=True)

    # -- views -----------------------------------------------------------------------------------

    @property
    def docs(self) -> dict[str, dict[str, Any]]:
        return {u: r for u, r in self.rows.items() if r["document_type"] == "source"}

    @property
    def annotations(self) -> dict[str, dict[str, Any]]:
        return {u: r for u, r in self.rows.items() if r["document_type"] == "annotation"}

    def live_annotations(self) -> list[dict[str, Any]]:
        return [a for a in self.annotations.values() if not a["archived"]]

    def _by_id(self, document_id: str) -> dict[str, Any]:
        return next(r for r in self.rows.values() if r["id"] == document_id)

    # -- transport -------------------------------------------------------------------------------

    def client(self, **kwargs: Any) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self._handle), base_url="http://mdrag.test", **kwargs)

    def calls(self, method: str, path_prefix: str = "") -> list[httpx.Request]:
        return [r for r in self.requests if r.method == method and r.url.path.startswith(path_prefix)]

    async def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if self.offline or path.startswith(self.offline_for):
            raise httpx.ConnectError("mdrag unreachable", request=request)
        if self.fail_with is not None:
            return _error(self.fail_with, "upstream_error", "boom")
        if not request.headers.get("authorization", "").removeprefix("Bearer").strip():
            return _error(401, "authentication_required", "no credential")
        if request.method == "GET" and path == "/api/v1/documents":
            return self._list(request)
        if request.method == "GET" and path.endswith("/passages"):
            return self._passages(path.split("/")[-2])
        if request.method == "GET" and path.startswith("/api/v1/documents/"):
            return self._detail(path.rsplit("/", 1)[-1])
        if request.method == "POST" and path == "/api/v1/ingest/annotation":
            return self._ingest_annotation(request, json.loads(request.content))
        if request.method == "POST" and path.endswith(("/archive", "/unarchive")):
            return self._archive_route(path.split("/")[-2], archived=path.endswith("/archive"))
        return _error(404, "route_not_found", path)

    # -- routes ----------------------------------------------------------------------------------

    def _summary(self, row: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": row["id"],
            "document_uid": row["document_uid"],
            "document_type": row["document_type"],
            "title": row["title"],
            "provider_type": row.get("provider_type"),
            "chunk_count": len(row.get("passages", [])),
        }

    def _list(self, request: httpx.Request) -> httpx.Response:
        q = request.url.params
        collection_id = q.get("collection_id")
        if collection_id not in self.readable:
            return _bare_403("Collection access denied")
        page, size = int(q.get("page", "1")), min(int(q.get("page_size", "20")), self.page_size_cap)
        rows = [r for r in self.rows.values() if r["collection_id"] == collection_id and not r["archived"]]
        if q.get("include_annotations", "true") == "false":
            rows = [r for r in rows if r["document_type"] != "annotation"]
        if "provider_type" in q:
            rows = [r for r in rows if r.get("provider_type") == q["provider_type"]]
        key = q.get("sort_by", "updated_at")
        rows.sort(
            key=lambda r: r["updated_at" if key == "updated_at" else "id"],
            reverse=q.get("sort_order", "desc") == "desc",
        )
        window = rows[(page - 1) * size : page * size]
        return httpx.Response(
            200,
            json={"documents": [self._summary(r) for r in window], "total": len(rows), "page": page, "page_size": size},
        )

    def _detail(self, uid: str) -> httpx.Response:
        row = self.rows.get(uid)
        if row is None:
            return _error(404, "document_not_found", "Document not found")
        if row["collection_id"] not in self.readable:
            return _bare_403("Collection access denied")
        body = {**self._summary(row), "content": row["content"], "chunk_count": None}  # mdrag#1923: never filled
        return httpx.Response(200, json=body)

    def _passages(self, uid: str) -> httpx.Response:
        row = self.rows.get(uid)
        if row is None:
            return _error(404, "document_not_found", "Document not found")
        if row["collection_id"] not in self.readable:
            return _bare_403("Collection access denied")
        items = [{"chunk_index": i, "content": c} for i, c in enumerate(row["passages"])]
        return httpx.Response(200, json={"document_uid": uid, "passages": items, "total": len(items)})

    def _ingest_annotation(self, request: httpx.Request, body: dict[str, Any]) -> httpx.Response:
        if body["collection_id"] not in self.writable:
            return _bare_403(f"no write access to {body['collection_id']}")
        if body["kind"] in self.owned_kinds and not request.headers.get("x-dc-app-credential"):
            return _error(403, "owned_kind_not_owned", f"kind {body['kind']} is owned by an app")
        supports = []
        for support in body["annotates"]:  # fill_citations
            cited = next((r for r in self.docs.values() if r["id"] == support["document_uid"]), None)
            if cited is None:
                if support.get("quotation") is not None:
                    return _error(
                        422, "cited_document_not_found", f"cited document {support['document_uid']} not found"
                    )
                supports.append(support)
                continue
            if support.get("quotation") is not None and _norm(support["quotation"]) not in _norm(cited["content"]):
                return _error(422, "citation_quote_not_found", "quotation not in the cited document")
            supports.append({**support, "content_hash": support.get("content_hash") or cited["content_hash"]})
        key = body.get("idempotency_key")
        source_url = f"annotation://{body['kind']}/{key}" if key else f"annotation://{body['kind']}/random"
        uid = str(uuid5(NAMESPACE_URL, source_url))
        existing = self.rows.get(uid)
        if existing and existing["collection_id"] != body["collection_id"]:
            return _error(
                409, "annotation_collection_conflict", f"Annotation {uid} already belongs to another collection"
            )
        self.rows[uid] = {
            **body,
            "annotates": supports,
            "id": existing["id"] if existing else f"a{self._tick():023x}",
            "document_uid": uid,
            "document_type": "annotation",
            "title": "Annotation",
            "content": body.get("content", ""),
            "passages": [],
            "source_url": source_url,
            "archived": existing["archived"] if existing else False,  # an upsert never touches archived
            "updated_at": self._tick(),
        }
        return httpx.Response(
            200,
            json={
                "status": "created",
                "document_uid": uid,
                "source_url": source_url,
                "kind": body["kind"],
                "annotates": supports,
                "provenance": body["provenance"],
            },
        )

    def _archive_route(self, uid: str, *, archived: bool) -> httpx.Response:
        row = self.rows.get(uid)
        if row is None:
            return _error(404, "document_not_found", "Document not found")
        if row["collection_id"] not in self.writable:
            return _bare_403("no write access")
        self._set_archived(uid, archived=archived)
        return httpx.Response(200, json={"document_uid": uid, "archived": archived})

    def _set_archived(self, uid: str, *, archived: bool) -> None:
        row = self.rows[uid]
        row["archived"] = archived
        for annotation in self.annotations.values():  # the cascade (#668 AC2)
            if any(s["document_uid"] == row["id"] for s in annotation.get("annotates", [])):
                annotation["archived"] = archived


def _bare_403(detail: str) -> httpx.Response:
    """mdrag's collection gates raise a plain `HTTPException(403)`: a `detail` and no `error_code` (documents/router.py)."""
    return httpx.Response(403, json={"detail": detail})


def _error(status: int, code: str, detail: str) -> httpx.Response:
    return httpx.Response(status, json={"detail": detail, "error_code": code, "trace_id": "t-1"})
