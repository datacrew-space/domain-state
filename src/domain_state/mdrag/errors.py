"""Named errors of the mdrag client. Each says what failed and carries what an operator needs to act on it.

None of these is a `DomainError`: they are infrastructure failures, not part of the R25 envelope. The mirror
handler lets transient ones propagate to the outbox, which keeps the entry for a later relay (a failed mirror never
fails the domain write), and dead-letters `permanent` ones, which no retry can fix. The source resolver lets them
fail the write that needed the check, since an unverified quotation must not be recorded.

`str(error)` never includes mdrag's `detail`: the service puts it in `MutationResult.warnings`, and a refusal's
detail can name another caller's Collection. Read `.detail` deliberately.
"""

from __future__ import annotations

from typing import ClassVar


class MdragError(Exception):
    """Base of every error the mdrag extra raises."""

    permanent: ClassVar[bool] = False
    """True when retrying the same entry cannot succeed."""


class MdragUnavailableError(MdragError):
    """mdrag could not be reached or answered 5xx. Retryable."""


class MdragRefusedError(MdragError):
    """mdrag answered a refusal. Carries mdrag's own envelope (`detail`, `error_code`, `trace_id`)."""

    def __init__(self, message: str, *, status: int, error_code: str | None, detail: str, trace_id: str | None) -> None:
        super().__init__(message)
        self.status = status
        self.error_code = error_code
        self.detail = detail
        self.trace_id = trace_id


class MdragCredentialRejectedError(MdragRefusedError):
    """401, or a 403 that is not about a Collection or an owned kind: the credential is bad, expired or lacks
    scope. Retryable once the host refreshes it."""


class MdragNotFoundError(MdragRefusedError):
    """404: mdrag has no such Document."""


class MdragCollectionAccessDeniedError(MdragRefusedError):
    """403 on a read that is not about an app or an owned kind. mdrag's Collection gates answer a bare 403 with no
    `error_code`, so any other GET 403 means the caller cannot read the Collection. For a citation that is "not
    found" (R23)."""


class MdragWriteDeniedError(MdragRefusedError):
    """403 on a write with no `error_code`: the caller cannot write the mirror Collection. Retryable: a grant can
    arrive later."""


class MdragKindRefusedError(MdragRefusedError):
    """403 `owned_kind_*` / `app_*`: the Annotation kind belongs to an app, or the app is not usable right now
    (e.g. `app_disabled`). Retryable: the app can be re-enabled."""


class MdragKindNotOwnedError(MdragKindRefusedError):
    """403 `owned_kind_not_owned` or `app_credential_not_allowed_for_slug`: the credential is not the kind's
    owner. Needs configuration, not a retry."""

    permanent = True


PERMANENT_KIND_CODES = frozenset({"owned_kind_not_owned", "app_credential_not_allowed_for_slug"})


class MdragAnnotationCollectionConflictError(MdragRefusedError):
    """409: the Annotation already lives in another Collection and mdrag will not move it. The mirror Collection
    must stay stable per aggregate."""

    permanent = True


class MdragUnprocessableError(MdragRefusedError):
    """422: mdrag refused the Annotation as written, e.g. its quotation is no longer in the cited Document."""

    permanent = True


class MdragExtractedSetRefusedError(MdragRefusedError):
    """409 or 422 from `PUT /extracted-knowledge/sets`: nothing of the set was saved. Raised as itself for a code
    with no subclass below, e.g. a request that does not fit the contract (`validation_error`). The same request is
    refused again."""

    permanent = True


class MdragExtractedSourceChangedError(MdragExtractedSetRefusedError):
    """409 `extracted_knowledge_source_changed`: the source no longer has the content the run read.

    `permanent` because re-sending the same request cannot succeed: it names the old content hash. A later save can,
    but only as a new set, made by reading the source again."""


class MdragExtractedQuotationNotFoundError(MdragExtractedSetRefusedError):
    """422 `extracted_knowledge_quotation_not_found`: a support quotes text the source does not hold."""


class MdragExtractedSourceNotUsableError(MdragExtractedSetRefusedError):
    """422 `extracted_knowledge_source_not_usable`: the Document named as the source is not a live Source."""


class MdragPerDocumentReadersError(MdragExtractedSetRefusedError):
    """422 `extracted_knowledge_document_grain`: the Collection gives each Document its own readers. Save to a
    Collection whose readers read every Document in it."""


class MdragExtractedSecretIdentifierError(MdragExtractedSetRefusedError):
    """422 `extracted_knowledge_identifier_holds_secret`: a field mdrag never redacts (an item key, kind,
    registration or workflow name) holds a secret-shaped value."""


class MdragExtractedIdCollisionError(MdragExtractedSetRefusedError):
    """409 `extracted_knowledge_id_collision`: an item's id belongs to a Document of another type."""


EXTRACTED_SET_ERRORS: dict[str, type[MdragExtractedSetRefusedError]] = {
    "extracted_knowledge_source_changed": MdragExtractedSourceChangedError,
    "extracted_knowledge_quotation_not_found": MdragExtractedQuotationNotFoundError,
    "extracted_knowledge_source_not_usable": MdragExtractedSourceNotUsableError,
    "extracted_knowledge_document_grain": MdragPerDocumentReadersError,
    "extracted_knowledge_identifier_holds_secret": MdragExtractedSecretIdentifierError,
    "extracted_knowledge_id_collision": MdragExtractedIdCollisionError,
}


class MdragGraphSetRefusedError(MdragRefusedError):
    """409 or 422 from `PUT /graph-facts/sets`: nothing of the set was saved. Raised as itself for a code with no
    subclass below, e.g. a request that does not fit the contract (`validation_error`). The same request is refused
    again."""

    permanent = True


class MdragGraphSourceChangedError(MdragGraphSetRefusedError):
    """409 `graph_facts_source_changed`: the source no longer has the content the run read.

    `permanent` because re-sending the same request cannot succeed: it names the old content hash. A later save can,
    but only as a new set, made by reading the source again."""


class MdragGraphQuotationNotFoundError(MdragGraphSetRefusedError):
    """422 `graph_facts_quotation_not_found`: a support quotes text the source does not hold."""


class MdragGraphSourceNotUsableError(MdragGraphSetRefusedError):
    """422 `graph_facts_source_not_usable`: the Document named as the source is not a live Source."""


class MdragGraphPerDocumentReadersError(MdragGraphSetRefusedError):
    """422 `graph_facts_document_grain`: the Collection gives each Document its own readers. Save to a Collection
    whose readers read every Document in it."""


class MdragGraphSecretIdentifierError(MdragGraphSetRefusedError):
    """422 `graph_facts_identifier_holds_secret`: a field mdrag never redacts (a node or edge key, type, relation,
    registration or workflow name) holds a secret-shaped value."""


GRAPH_SET_ERRORS: dict[str, type[MdragGraphSetRefusedError]] = {
    "graph_facts_source_changed": MdragGraphSourceChangedError,
    "graph_facts_quotation_not_found": MdragGraphQuotationNotFoundError,
    "graph_facts_source_not_usable": MdragGraphSourceNotUsableError,
    "graph_facts_document_grain": MdragGraphPerDocumentReadersError,
    "graph_facts_identifier_holds_secret": MdragGraphSecretIdentifierError,
}


class MdragContractError(MdragError):
    """mdrag answered 2xx with a body that is not the documented shape: the client and mdrag disagree."""


class MirrorPayloadError(MdragError):
    """An outbox entry on the mirror topic is not a mirror message (missing field, unknown `action`)."""

    permanent = True


class MirrorPrincipalError(MdragError):
    """The principal to mirror as is not a stable principal id (R21): an email, or empty. Nothing is sent."""

    permanent = True


class UnsupportedLedgerStoreError(MdragError):
    """`StoreMirrorLedger` or `StoreDeadLetters` was given a store with no durable tables beside its outbox
    (`InMemoryStore` is lost on restart, which is what the store-backed ledger exists to avoid)."""


class MirrorLeaseLostError(MdragError):
    """A ledger write was made through a lease its holder no longer holds: the block has exited, or the lease
    expired (the holder stalled past `lease_seconds` without renewing) and another worker may have taken the key.
    Nothing was written. Retryable: the outbox redelivers the entry, and the ledger drops it if it was done."""


class CorruptMirrorRecordError(MdragError):
    """A ledger row holds a value the mirror never writes (e.g. an `action` other than upsert or withdraw): the
    table was edited by hand or by something else. Not guessed at, since the wrong guess archives or revives an
    Annotation."""
