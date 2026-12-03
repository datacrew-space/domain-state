"""Typed domain errors, one per `ErrorCode` (R25).

The core raises these and never formats HTTP; the FastAPI layer maps `code`/`http_status`/`payload()`
onto the envelope. `hint` is a sentence an agent can act on.
"""

from __future__ import annotations

from typing import Any, ClassVar

from domain_state.types import ErrorCode


class DomainError(Exception):
    code: ClassVar[ErrorCode]
    http_status: ClassVar[int]
    retryable: ClassVar[bool] = False
    default_hint: ClassVar[str | None] = None

    def __init__(
        self,
        message: str,
        *,
        field: str | None = None,
        item_id: str | None = None,
        hint: str | None = None,
        current_version: int | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.field = field
        self.item_id = item_id
        self.hint = hint if hint is not None else self.default_hint
        self.current_version = current_version
        self.details: dict[str, Any] = dict(details or {})

    def payload(self) -> dict[str, Any]:
        """The envelope's inner `error` object (R25), plus `details` for code-specific extras."""
        body: dict[str, Any] = {"code": self.code.value, "message": self.message, "retryable": self.retryable}
        for key in ("field", "item_id", "hint", "current_version"):
            value = getattr(self, key)
            if value is not None:
                body[key] = value
        if self.details:
            body["details"] = self.details
        return body


class ValidationFailedError(DomainError):
    code = ErrorCode.validation_failed
    http_status = 422


class FieldNotWritableError(DomainError):
    """Also used when the caller's role may not perform an op at all (the registry has no `forbidden`)."""

    code = ErrorCode.field_not_writable
    http_status = 403


class VersionRequiredError(DomainError):
    code = ErrorCode.version_required
    http_status = 428
    default_hint = "Read the aggregate (or its outline) and resend with base_version set to its version."


class VersionConflictError(DomainError):
    """Carries the current state of every touched item so the caller can rebase without a read (R15, R16)."""

    code = ErrorCode.version_conflict
    http_status = 409
    retryable = True

    def __init__(
        self,
        message: str,
        *,
        current_version: int | None = None,
        current_items: list[dict[str, Any]] | None = None,
        touched_items_changed: bool | None = None,
        hint: str | None = None,
        **kwargs: Any,
    ) -> None:
        if hint is None:
            hint = (
                "The items you touched are unchanged; retry with base_version=current_version."
                if touched_items_changed is False
                else "Re-read the touched items in current_items (or GET changes) and rebase before retrying."
            )
        super().__init__(message, current_version=current_version, hint=hint, **kwargs)
        self.current_items = list(current_items or [])
        self.touched_items_changed = touched_items_changed
        self.details.update({"current_items": self.current_items, "touched_items_changed": touched_items_changed})


class NotFoundError(DomainError):
    code = ErrorCode.not_found
    http_status = 404


class TransitionNotAllowedError(DomainError):
    code = ErrorCode.transition_not_allowed
    http_status = 409


class IdempotencyMismatchError(DomainError):
    code = ErrorCode.idempotency_mismatch
    http_status = 409
    default_hint = "This op_id was already used for a different request; mint a new op_id for a new change."


class OpRecordTakenError(IdempotencyMismatchError):
    """Raised by `Store.commit` when another commit already holds a live op record for the same `(key, op_id)`:
    the store's atomic uniqueness check (D8). The service catches it and answers with the winner's stored result
    (or `idempotency_mismatch` if the requests differ); it only reaches a caller who drives a store directly."""


class TurnInProgressError(DomainError):
    code = ErrorCode.turn_in_progress
    http_status = 409
    retryable = True


class DependencyUnavailableError(DomainError):
    code = ErrorCode.dependency_unavailable
    http_status = 503
    retryable = True


class TurnLockNotInspectableError(TypeError):
    """`DomainService.turn_holder` was asked of a service whose `turn_lock` cannot say who holds a key (no
    `holder`). A configuration error, not a request failure, so it is not a `DomainError`."""


class ListingNotSupportedError(TypeError):
    """Listing was asked of a service whose store does not implement `ListingStore` (a plugin written before
    listing existed). A configuration error, not a request failure, so it is not a `DomainError`; the router
    raises it when it is built, so the app fails at startup rather than on the first list."""


class NotListableError(ValueError):
    """`DomainService.list_own` was asked of an aggregate type that never declared `listable(...)`. Listing is opt-in
    per type, so a private kind (a per-user draft) is never listable by default. A caller bug, not a request failure."""


class GuardFailedError(DomainError):
    """Raised by a guard's check. The service fills `guard` with the guard's name when the check left it blank."""

    code = ErrorCode.guard_failed
    http_status = 422

    def __init__(self, detail: str, *, guard: str | None = None, **kwargs: Any) -> None:
        super().__init__(detail, **kwargs)
        self.guard = guard
        self.detail = detail
        if guard is not None:
            self.details["guard"] = guard

    def with_guard(self, name: str) -> GuardFailedError:
        if self.guard is None:
            self.guard = name
            self.details["guard"] = name
        return self


class RefBrokenError(DomainError):
    code = ErrorCode.ref_broken
    http_status = 422


ERRORS_BY_CODE: dict[ErrorCode, type[DomainError]] = {
    cls.code: cls
    for cls in (
        ValidationFailedError,
        FieldNotWritableError,
        VersionRequiredError,
        VersionConflictError,
        NotFoundError,
        TransitionNotAllowedError,
        IdempotencyMismatchError,
        TurnInProgressError,
        DependencyUnavailableError,
        GuardFailedError,
        RefBrokenError,
    )
}
