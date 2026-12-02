"""Citations (R29-R32, R6d, design D13): items that make claims about sources carry quoted citations to Documents in a
knowledge base; the quotation is checked against the source; a source still ingesting defers the item instead of
dropping or rejecting it; recorded citations are mirrored to that knowledge base through the outbox.

How a domain uses it (see tests/test_citations.py for a whole domain):

- subclass `CitedItem` for the item kind that cites;
- `aggregate_type.item_hook(quotation_in_source(resolver, collection=...))` to check quotes and defer;
- `aggregate_type.outbox_producer(citation_mirror(collection))` plus an outbox handler for
  `CITATION_MIRROR_TOPIC` on the service, to mirror recorded citations as Annotations;
- the host calls `DomainService.complete_pending(...)` when the knowledge base reports a Document finished ingesting.

The adapter for `SourceResolver` is the optional `domain-state[mdrag]` extra (`domain_state.mdrag`); `FakeSourceResolver` stands in for tests and for
downstream domains' tests.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from typing import Annotated, Any, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, field_validator

from domain_state.definition import HookOutcome, OutboxProducer
from domain_state.errors import GuardFailedError, RefBrokenError, ValidationFailedError
from domain_state.fields import derived, open_field
from domain_state.model import Item
from domain_state.ops import OpContext
from domain_state.ports import OutboxMessage

CITATION_MIRROR_TOPIC = "citation_mirror"
QUOTATION_GUARD = "quotation_not_in_source"


class Citation(BaseModel):
    """A knowledge-base `Annotation_Support` as a value object (R29). `document_id` is the Document's Mongo `_id` (R30c:
    never called `document_uid`). `content_hash` is set by the server when the quotation is checked."""

    model_config = ConfigDict(extra="forbid")

    document_id: str = Field(min_length=1)
    collection_id: str = Field(min_length=1)
    quotation: str
    locator: str | None = None
    polarity: Literal["supports", "invalidates"] = "supports"
    content_hash: str | None = None

    @field_validator("quotation")
    @classmethod
    def _quotation_not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("a citation quotes its source: quotation must be non-empty (R30b)")
        return value


def citation_id(citation: Citation | Mapping[str, Any]) -> str:
    """A citation's identity (R32): a hash of what it claims, `(document_id, polarity, whitespace-normalised
    quotation)`. Citations are an unordered set, so nothing positional is part of it. `locator` and `content_hash`
    are not (best-effort and server-set), and two citations with the same identity are the same citation."""
    get = citation.get if isinstance(citation, Mapping) else lambda k, d=None: getattr(citation, k, d)
    claim = "\x1f".join(
        (str(get("document_id")), str(get("polarity", "supports")), " ".join(str(get("quotation")).split()))
    )
    return hashlib.sha256(claim.encode()).hexdigest()[:24]


class CitedItem(Item):
    """Base for an item kind that cites sources. `citation_status` is `recorded` once every cited Document
    resolved and every quotation was found in it, `pending_source` while any source is still ingesting (R6d).
    Both status fields are server-owned; `pending_warning` says why a pending item could not complete."""

    citations: list[Citation] = open_field(default_factory=list)
    citation_status: Literal["recorded", "pending_source"] = derived("recorded")
    pending_warning: str | None = derived(None)


class ResolvedSource(BaseModel):
    kind: Literal["resolved"] = "resolved"
    text: str
    content_hash: str


class Pending(BaseModel):
    kind: Literal["pending"] = "pending"


class NotFound(BaseModel):
    kind: Literal["not_found"] = "not_found"


SourceResult = Annotated[ResolvedSource | Pending | NotFound, Field(discriminator="kind")]
_SOURCE_RESULT: TypeAdapter[ResolvedSource | Pending | NotFound] = TypeAdapter(SourceResult)


@runtime_checkable
class SourceResolver(Protocol):
    """Looks a cited Document up in the knowledge base: its text and content hash, still ingesting, or unknown. `ctx` is the
    request's `OpContext`: the lookup is made as that caller (R23), so an adapter derives the
    credential from `ctx.principal` per call and holds none of its own."""

    async def resolve(
        self, document_id: str, collection_id: str, ctx: OpContext
    ) -> ResolvedSource | Pending | NotFound: ...


def content_hash_of(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


class FakeSourceResolver:
    """In-memory `SourceResolver` for tests: documents are added as text, marked pending, or absent."""

    def __init__(self) -> None:
        self._docs: dict[tuple[str, str], ResolvedSource | Pending] = {}

    def add(self, document_id: str, collection_id: str, text: str, *, content_hash: str | None = None) -> None:
        self._docs[(document_id, collection_id)] = self.resolved(text, content_hash=content_hash)

    def mark_pending(self, document_id: str, collection_id: str) -> None:
        self._docs[(document_id, collection_id)] = Pending()

    def remove(self, document_id: str, collection_id: str) -> None:
        self._docs.pop((document_id, collection_id), None)

    @staticmethod
    def resolved(text: str, *, content_hash: str | None = None) -> ResolvedSource:
        return ResolvedSource(text=text, content_hash=content_hash or content_hash_of(text))

    async def resolve(
        self, document_id: str, collection_id: str, ctx: OpContext
    ) -> ResolvedSource | Pending | NotFound:
        return self._docs.get((document_id, collection_id), NotFound())


def normalise_whitespace(text: str) -> str:
    return " ".join(text.split())


class QuotationInSource:
    """The `ItemHook` behind `quotation_in_source`. See that function."""

    def __init__(self, resolver: SourceResolver, *, collection: str, field: str, name: str) -> None:
        self.resolver = resolver
        self.applies_to = collection
        self.field = field
        self.name = name

    async def on_write(self, ctx: Any, before: Item | None, after: Item) -> dict[str, Any] | None:
        citations: list[Citation] = getattr(after, self.field)
        if before is not None and _claims(getattr(before, self.field)) == _claims(citations):
            # Not a new claim, so nothing is re-resolved. content_hash is the server's (finding 5): whatever hash
            # the caller resent, the stored one is put back.
            kept = [c.model_dump(mode="json") for c in getattr(before, self.field)]
            return {self.field: kept} if kept != [c.model_dump(mode="json") for c in citations] else None
        if not citations:
            return {"citation_status": "recorded", "pending_warning": None}
        results = [await self.resolver.resolve(c.document_id, c.collection_id, ctx) for c in citations]
        return self._evaluate(citations, results, completing=False).updates

    async def complete(self, ctx: Any, item: Item, result: Any) -> HookOutcome:
        if getattr(item, "citation_status", None) != "pending_source":
            return HookOutcome(warning=f"item {item.id} is not pending_source; nothing to complete")
        if not isinstance(result, Mapping) or "kind" in result:
            # Finding 2: a bare result cannot say which document finished, so it could land on whatever the item
            # cites by the time the hook runs (an edit in between retargets it). Completion is bound by id.
            raise ValidationFailedError(
                f"completing {item.id} needs a mapping from document_id to that document's result",
                item_id=item.id,
                hint="Pass {document_id: ResolvedSource | Pending | NotFound} for the document that finished ingesting.",
            )
        citations: list[Citation] = getattr(item, self.field)
        cited = {c.document_id for c in citations}
        if not cited & set(result):
            names = ", ".join(sorted(result))
            return HookOutcome(warning=f"item {item.id} no longer cites {names}; nothing to complete")
        results = []
        for citation in citations:
            if citation.document_id in result:
                results.append(_as_result(result[citation.document_id]))
            else:
                results.append(await self.resolver.resolve(citation.document_id, citation.collection_id, ctx))
        return self._evaluate(citations, results, completing=True)

    def _evaluate(self, citations: Sequence[Citation], results: Sequence[Any], *, completing: bool) -> HookOutcome:
        missing = sorted({c.document_id for c, r in zip(citations, results, strict=True) if isinstance(r, NotFound)})
        if missing:
            ids = ", ".join(missing)
            if not completing:
                raise RefBrokenError(
                    f"cited document {ids} is not in the knowledge-base collection",
                    field=self.field,
                    hint="Cite only ingested sources: save the source to the knowledge base first. "
                    "A source that is still ingesting is accepted and the item is kept pending.",
                )
            # Documented choice (design, Extension decisions): never drop, never fail the completion call; the
            # item stays pending with the reason on it, so a later completion (after re-ingest) can still finish.
            message = f"source {ids} not found after it was pending; the item stays pending_source"
            return HookOutcome(updates={"pending_warning": message}, warning=message)
        if any(isinstance(r, Pending) for r in results):
            if completing:
                return HookOutcome(warning="a cited source is still pending; the item stays pending_source")
            # A pending citation has no checked hash yet; a caller-sent one is dropped (finding 5).
            unchecked = [c.model_copy(update={"content_hash": None}).model_dump(mode="json") for c in citations]
            return HookOutcome(
                updates={self.field: unchecked, "citation_status": "pending_source", "pending_warning": None}
            )
        checked = []
        for citation, source in zip(citations, results, strict=True):
            if normalise_whitespace(citation.quotation) not in normalise_whitespace(source.text):
                raise GuardFailedError(
                    f"quotation {citation.quotation!r} does not occur in document {citation.document_id}",
                    guard=self.name,
                    field=self.field,
                    hint="Quote the source verbatim (whitespace may differ), or cite the document that says it.",
                )
            checked.append(citation.model_copy(update={"content_hash": source.content_hash}).model_dump(mode="json"))
        return HookOutcome(updates={self.field: checked, "citation_status": "recorded", "pending_warning": None})


def _claims(citations: Sequence[Citation]) -> list[dict[str, Any]]:
    """The citations as claims, in a canonical order: reordering a set of citations is not a new claim."""
    return sorted((c.model_dump(exclude={"content_hash"}) for c in citations), key=lambda c: citation_id(c))


def _as_result(value: Any) -> ResolvedSource | Pending | NotFound:
    if isinstance(value, (ResolvedSource, Pending, NotFound)):
        return value
    return _SOURCE_RESULT.validate_python(value)


def quotation_in_source(
    resolver: SourceResolver, *, collection: str, field: str = "citations", name: str = QUOTATION_GUARD
) -> QuotationInSource:
    """R30/R30b as an `ItemHook` for `collection` (items must be `CitedItem`s). On every write that changes an
    item's citations it resolves each cited Document: all resolved -> each quotation must occur in the text
    (whitespace-normalised) or the op fails `guard_failed` with guard `quotation_not_in_source`, and each
    citation gets the Document's `content_hash`; any still ingesting -> the item is kept `pending_source` with no
    hashes; any unknown -> `ref_broken`. A caller-sent `content_hash` is never kept. `DomainService.complete_pending`
    finishes a pending item through `complete`, with `{document_id: result}` for the document that finished."""
    return QuotationInSource(resolver, collection=collection, field=field, name=name)


def citation_mirror(collection: str, *, field: str = "citations") -> OutboxProducer:
    """An outbox producer (R32): for each item of `collection` whose citations became `recorded` or changed in a
    commit, one `CITATION_MIRROR_TOPIC` message per citation, keyed `{aggregate_id}:{item_id}:{citation_id}` (see
    `citation_id`; order never matters) so the mirror upserts idempotently. A citation that was mirrored and
    is no longer on the item gets an `action: "withdraw"` message under its old key. Pending items are not mirrored
    until they complete."""

    def produce(aggregate_id: str, frames: list[Any], state: dict[str, Any]) -> list[OutboxMessage]:
        changes: dict[str, tuple[dict[str, Any] | None, dict[str, Any] | None]] = {}
        for frame in frames:
            if frame.type == "aggregate_imported":
                for item in frame.after.get(collection, []):
                    changes[item["id"]] = (None, item)
            elif frame.collection == collection and frame.item_id is not None:
                first_before = changes[frame.item_id][0] if frame.item_id in changes else frame.before
                changes[frame.item_id] = (first_before, frame.after)

        def message(item_id: str, cid: str, action: str, citation: dict[str, Any]) -> OutboxMessage:
            return OutboxMessage(
                topic=CITATION_MIRROR_TOPIC,
                key=f"{aggregate_id}:{item_id}:{cid}",
                payload={
                    "aggregate_id": aggregate_id,
                    "collection": collection,
                    "item_id": item_id,
                    "citation_id": cid,
                    "action": action,
                    "citation": citation,
                },
            )

        messages = []
        for item_id, (before, after) in changes.items():
            was_mirrored = before is not None and before.get("citation_status") == "recorded"
            old = {citation_id(c): c for c in (before.get(field) or [])} if was_mirrored else {}
            if after is None or after.get("citation_status") != "recorded":
                new: dict[str, dict[str, Any]] = {}
                if after is not None:
                    continue  # went pending: nothing to mirror until it completes
            else:
                new = {citation_id(c): c for c in (after.get(field) or [])}
            if was_mirrored and old == new:
                continue
            messages += [message(item_id, cid, "withdraw", c) for cid, c in old.items() if cid not in new]
            messages += [message(item_id, cid, "upsert", c) for cid, c in new.items()]
        return messages

    return produce
