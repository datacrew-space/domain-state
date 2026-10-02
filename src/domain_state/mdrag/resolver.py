"""`MdragSourceResolver`: the `SourceResolver` port over mdrag's public knowledge API."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from domain_state.citations import NotFound, Pending, ResolvedSource, content_hash_of
from domain_state.mdrag.client import DocumentDetail, MdragClient, MdragCredential
from domain_state.mdrag.errors import MdragCollectionAccessDeniedError, MdragNotFoundError
from domain_state.ops import OpContext

PASSAGE_SEPARATOR = "\n\n"

CredentialFor = Callable[[OpContext], Awaitable[MdragCredential]]
"""The host's answer to "what credential does this caller's lookup carry?". Called once per `resolve`, with the
request's `OpContext`, so every check runs as the user or agent who made the write (mdrag#1639, R23) and no
credential is fixed when the Domain is defined.

`DomainService.complete_pending` is called by the host when a source finishes ingesting, usually from a worker, so
its `ctx` may carry a system principal rather than the user who cited the source. `credential_for` must return a
credential that can read the cited Collection for such a principal too (or the lookup is NotFound, R23)."""


class MdragSourceResolver:
    """Resolves `(document_id, collection_id)` to the Document's text, as the caller in `ctx`.

    - `document_id` is the Document's Mongo `_id` (R30c). mdrag reads a Document by its content-derived
      `document_uid`, so the `_id` is found by paging the named Collection's source Documents, oldest first
      (workaround for mdrag#1923). Archived Documents are not listed and so resolve as `NotFound`.
    - A Collection the caller cannot read answers `NotFound`, the same as a Document that does not exist (R23):
      on a read, any 403 that is not about an app or an owned kind (`app_*`, `owned_kind_*`, which raise).
    - A Document with no text and no Passages yet is a save stub still ingesting: `Pending` (R6d). mdrag does not
      expose the ingest status, so "no text yet" is the observable signal (mdrag#1923).
    - The text is the Document's content; if that is empty, its Passages are fetched and joined in order. The
      detail route reports no chunk count (mdrag#1923), so the Passages are asked for whatever the count says.
    - `content_hash` is `content_hash_of(text)`: the API does not return mdrag's stored hash (mdrag#1923), and drift
      (R31) only needs the same function on both sides of the comparison.
    - mdrag being unreachable raises (`MdragUnavailableError`): an unverified quotation must not be recorded.
    """

    def __init__(self, client: MdragClient, credential_for: CredentialFor) -> None:
        self._client = client
        self._credential_for = credential_for

    async def resolve(
        self, document_id: str, collection_id: str, ctx: OpContext
    ) -> ResolvedSource | Pending | NotFound:
        credential = await self._credential_for(ctx)
        try:
            document = await self._find(credential, document_id, collection_id)
            if document is None:
                return NotFound()
            text = document.content
            if not text.strip():
                passages = await self._client.get_passages(credential, document.document_uid)
                text = PASSAGE_SEPARATOR.join(passages)
        except (MdragCollectionAccessDeniedError, MdragNotFoundError):
            return NotFound()
        if not text.strip():
            return Pending()
        return ResolvedSource(text=text, content_hash=content_hash_of(text))

    async def _find(self, credential: MdragCredential, document_id: str, collection_id: str) -> DocumentDetail | None:
        page, seen = 1, 0
        while True:
            rows, total = await self._client.list_documents(credential, collection_id, page=page)
            for row in rows:
                if row.id == document_id:
                    return await self._client.get_document(credential, row.document_uid)
            seen += len(rows)
            if not rows or seen >= total:
                return None
            page += 1
