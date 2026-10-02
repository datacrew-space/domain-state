"""`MdragSourceResolver`: the `SourceResolver` port over mdrag's public knowledge API."""

from __future__ import annotations

from domain_state.citations import NotFound, Pending, ResolvedSource, content_hash_of
from domain_state.mdrag.client import DocumentDetail, MdragClient, MdragCredential
from domain_state.mdrag.errors import MdragCollectionAccessDeniedError, MdragNotFoundError

PASSAGE_SEPARATOR = "\n\n"


class MdragSourceResolver:
    """Resolves `(document_id, collection_id)` to the Document's text, bound to one caller's credential (the port
    carries no principal, so build one per request or agent turn).

    - `document_id` is the Document's Mongo `_id` (R30c). mdrag reads a Document by its content-derived
      `document_uid`, so the `_id` is found by paging the named Collection's listing. Archived Documents are not
      listed and so resolve as `NotFound`.
    - A Collection the caller cannot read answers `NotFound`, the same as a Document that does not exist (R23).
    - A Document with no text and no Passages yet is a save stub still ingesting: `Pending` (R6d). mdrag's
      knowledge API does not expose the ingest status, so "no text yet" is the observable signal.
    - The text is the Document's content; if that is empty but it has Passages, they are joined in order.
    - `content_hash` is `content_hash_of(text)`: the API does not return mdrag's stored hash, and drift (R31)
      only needs the same function on both sides of the comparison.
    - mdrag being unreachable, or refusing the credential, raises (`MdragUnavailableError`,
      `MdragCredentialRejectedError`): an unverified quotation must not be recorded.
    """

    def __init__(self, client: MdragClient, credential: MdragCredential) -> None:
        self._client = client
        self._credential = credential

    async def resolve(self, document_id: str, collection_id: str) -> ResolvedSource | Pending | NotFound:
        try:
            document = await self._find(document_id, collection_id)
            if document is None:
                return NotFound()
            text = document.content
            if not text.strip() and document.chunk_count:
                passages = await self._client.get_passages(self._credential, document.document_uid)
                text = PASSAGE_SEPARATOR.join(passages)
        except (MdragCollectionAccessDeniedError, MdragNotFoundError):
            return NotFound()
        if not text.strip():
            return Pending()
        return ResolvedSource(text=text, content_hash=content_hash_of(text))

    async def _find(self, document_id: str, collection_id: str) -> DocumentDetail | None:
        page, seen = 1, 0
        while True:
            rows, total = await self._client.list_documents(self._credential, collection_id, page=page)
            for row in rows:
                if row.id == document_id:
                    return await self._client.get_document(self._credential, row.document_uid)
            seen += len(rows)
            if not rows or seen >= total:
                return None
            page += 1
