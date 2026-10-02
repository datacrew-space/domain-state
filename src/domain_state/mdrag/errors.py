"""Named errors of the mdrag client. Each says what failed and carries what an operator needs to act on it.

None of these is a `DomainError`: they are infrastructure failures, not part of the R25 envelope. The mirror
handler lets them propagate to the outbox, which keeps the entry for a later relay (a failed mirror never fails
the domain write); the source resolver lets them fail the write that needed the check, since an unverified
quotation must not be recorded.
"""

from __future__ import annotations


class MdragError(Exception):
    """Base of every error the mdrag extra raises."""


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
    """401 or 403 on a route that is not a Collection read check: the credential is bad, expired or lacks the role."""


class MdragNotFoundError(MdragRefusedError):
    """404: mdrag has no such Document."""


class MdragCollectionAccessDeniedError(MdragRefusedError):
    """403 on a read of a Collection the caller cannot read. For a citation this means "not found" (R23)."""


class MdragAnnotationCollectionConflictError(MdragRefusedError):
    """409: the Annotation already lives in another Collection and mdrag will not move it. The mirror Collection
    must stay stable per aggregate; changing it needs a new key (or an mdrag-side move)."""


class MdragContractError(MdragError):
    """mdrag answered 2xx with a body that is not the documented shape: the client and mdrag disagree."""


class MirrorPayloadError(MdragError):
    """An outbox entry on the mirror topic is not a mirror message (missing field, unknown `action`)."""


class MirrorPrincipalError(MdragError):
    """The principal to mirror as is not a stable principal id (R21): an email, or empty. Nothing is sent."""
