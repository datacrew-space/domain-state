"""`CitationMirrorHandler`: delivers `citation_mirror` outbox entries to mdrag as Annotations (R32).

The wire contract (do not change it without a migration; changing the key orphans existing Annotations):

- `kind` is the plugin's owned Annotation kind, fixed per handler.
- `idempotency_key = "{aggregate_id}:{item_id}:{citation_id}"`. mdrag derives the Annotation's identity from
  `(kind, idempotency_key)`, so the same citation always lands on the same Annotation: a replay upserts.
- the Annotation's Collection is stable per aggregate (mdrag refuses to move an Annotation between Collections).
- `upsert` writes the Annotation, then unarchives it: an earlier withdraw archived it, and an upsert alone does not
  bring it back.
- `withdraw` archives it (reversible, drops out of search, keeps history); nothing is ever deleted.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal

from domain_state.mdrag.client import MdragClient, MdragCredential
from domain_state.mdrag.errors import MirrorPayloadError, MirrorPrincipalError
from domain_state.ports import OutboxEntry

Provenance = Literal["reproducible", "ai_assisted", "human"]


@dataclass(frozen=True)
class MirrorCaller:
    """Who a mirror write is made as. `credential` is forwarded to mdrag as given; `principal_id` is the stable
    id of the original actor (R21), recorded as the Annotation's `annotator_id`. Never an email."""

    credential: MdragCredential
    principal_id: str
    provenance: Provenance = "ai_assisted"


CallerForEntry = Callable[[OutboxEntry], Awaitable[MirrorCaller]]
"""The host's answer to "who is this entry mirrored as?". The outbox entry names the aggregate and version, so a
host can look the original actor up from its op log and mint or exchange the credential to go with it."""

CollectionForEntry = Callable[[OutboxEntry], str]

_REQUIRED = ("aggregate_id", "item_id", "citation_id", "action", "citation")


class CitationMirrorHandler:
    """An `OutboxHandler` for `CITATION_MIRROR_TOPIC`. Raises on any failure so the outbox keeps the entry for
    the repair relay; the service turns that into a warning, never a failed domain write."""

    def __init__(
        self,
        client: MdragClient,
        *,
        kind: str,
        collection_id: str | CollectionForEntry,
        caller: CallerForEntry,
        annotator_version: str,
    ) -> None:
        self._client = client
        self._kind = kind
        self._collection = collection_id if callable(collection_id) else (lambda _entry: collection_id)
        self._caller = caller
        self._annotator_version = annotator_version

    async def handle(self, entry: OutboxEntry) -> None:
        payload = entry.payload
        missing = [k for k in _REQUIRED if k not in payload]
        if missing:
            raise MirrorPayloadError(f"outbox entry {entry.id} lacks {', '.join(missing)}")
        action = payload["action"]
        if action not in ("upsert", "withdraw"):
            raise MirrorPayloadError(f"outbox entry {entry.id}: unknown mirror action {action!r}")
        caller = await self._caller(entry)
        _require_principal_id(caller.principal_id)
        document_uid = await self._client.upsert_annotation(caller.credential, self._annotation(entry, caller))
        await self._client.set_archived(caller.credential, document_uid, archived=action == "withdraw")

    def _annotation(self, entry: OutboxEntry, caller: MirrorCaller) -> dict[str, Any]:
        p = entry.payload
        citation = p["citation"]
        support = {
            "document_uid": citation["document_id"],  # mdrag's Annotation_Support holds the Document's Mongo _id
            "polarity": citation.get("polarity", "supports"),
            "quotation": citation["quotation"],
            "locator": citation.get("locator"),
            "content_hash": citation.get("content_hash"),
        }
        return {
            "kind": self._kind,
            "idempotency_key": f"{p['aggregate_id']}:{p['item_id']}:{p['citation_id']}",
            "collection_id": self._collection(entry),
            "annotates": [support],
            "payload": {
                "aggregate_id": p["aggregate_id"],
                "collection": p.get("collection"),
                "item_id": p["item_id"],
                "citation_id": p["citation_id"],
            },
            "content": f"> {' '.join(str(citation['quotation']).split())}",
            "provenance": caller.provenance,
            "annotator_id": caller.principal_id,
            "annotator_version": self._annotator_version,
        }


def _require_principal_id(principal_id: str) -> None:
    if not principal_id or "@" in principal_id:
        raise MirrorPrincipalError("the mirror's actor must be a stable principal id, not an email or empty (R21)")
