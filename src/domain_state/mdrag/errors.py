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
    """403 `collection_access_denied` on a read: the caller cannot read the Collection. For a citation this
    means "not found" (R23)."""


class MdragWriteDeniedError(MdragRefusedError):
    """403 `collection_access_denied` on a write: the caller cannot write the mirror Collection. Retryable: a
    grant can arrive later."""


class MdragKindRefusedError(MdragRefusedError):
    """403 `owned_kind_*` / `app_*`: the Annotation kind belongs to an app and the request lacks its credential.
    Needs configuration, not a retry."""

    permanent = True


class MdragAnnotationCollectionConflictError(MdragRefusedError):
    """409: the Annotation already lives in another Collection and mdrag will not move it. The mirror Collection
    must stay stable per aggregate."""

    permanent = True


class MdragUnprocessableError(MdragRefusedError):
    """422: mdrag refused the Annotation as written, e.g. its quotation is no longer in the cited Document."""

    permanent = True


class MdragContractError(MdragError):
    """mdrag answered 2xx with a body that is not the documented shape: the client and mdrag disagree."""


class MirrorPayloadError(MdragError):
    """An outbox entry on the mirror topic is not a mirror message (missing field, unknown `action`)."""

    permanent = True


class MirrorPrincipalError(MdragError):
    """The principal to mirror as is not a stable principal id (R21): an email, or empty. Nothing is sent."""

    permanent = True
