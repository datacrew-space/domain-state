"""The one error envelope (R25) and the handlers that put every error on it.

`DomainError`s map through their own `http_status` and `payload()`. Request validation failures become
`validation_failed` with the offending `field`. Unknown routes are `not_found`. Anything else is not a
domain error and is left alone, so a bug surfaces as a plain 500 instead of a well-formed lie.
"""

from typing import Any

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exception_handlers import http_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.exceptions import HTTPException as StarletteHTTPException

from domain_state.errors import DomainError, NotFoundError, ValidationFailedError
from domain_state.types import ErrorCode


class ErrorBody(BaseModel):
    """The envelope's `error` object. `details` holds code-specific extras: `current_items` and
    `touched_items_changed` on a version conflict, `guard` on a guard failure, `errors` on validation."""

    model_config = ConfigDict(extra="allow")

    code: ErrorCode
    message: str
    retryable: bool
    field: str | None = None
    item_id: str | None = None
    hint: str | None = Field(default=None, description="What to do next, in a sentence an agent can act on.")
    current_version: int | None = None
    details: dict[str, Any] | None = None


class ErrorEnvelope(BaseModel):
    """Every error response on every route (R25)."""

    error: ErrorBody


def envelope_response(err: DomainError, headers: dict[str, str] | None = None) -> JSONResponse:
    return JSONResponse(
        status_code=err.http_status, content=jsonable_encoder({"error": err.payload()}), headers=headers
    )


def _field_from_loc(loc: tuple[Any, ...] | list[Any]) -> str | None:
    """`("body", "data", "title")` -> `data.title`; `("query", "since_version")` -> `since_version`."""
    parts = list(loc)
    if parts and parts[0] in ("body", "query", "path", "header", "cookie"):
        parts = parts[1:]
    return ".".join(str(p) for p in parts) or None


async def _domain_error(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, DomainError)
    return envelope_response(exc)


async def _request_validation(request: Request, exc: Exception) -> JSONResponse:
    assert isinstance(exc, RequestValidationError)
    errors = list(exc.errors())
    first = errors[0] if errors else {"loc": (), "msg": "invalid request"}
    field = _field_from_loc(first.get("loc", ()))
    cleaned = [{k: v for k, v in e.items() if k in ("type", "loc", "msg")} for e in errors]
    err = ValidationFailedError(
        f"{field + ': ' if field else ''}{first.get('msg', 'invalid request')}",
        field=field,
        hint="Fix the named field and resend; the request schema is in the OpenAPI document.",
        details={"errors": cleaned},
    )
    return envelope_response(err)


async def _http_exception(request: Request, exc: Exception) -> Any:
    assert isinstance(exc, StarletteHTTPException)
    if exc.status_code == 404:
        return envelope_response(NotFoundError(f"no route for {request.method} {request.url.path}"))
    if exc.status_code == 405:
        err = ValidationFailedError(
            f"{request.method} is not allowed on {request.url.path}",
            hint="Check the OpenAPI document for the operations this path offers.",
        )
        return JSONResponse(status_code=405, content={"error": err.payload()}, headers=getattr(exc, "headers", None))
    return await http_exception_handler(request, exc)


def install_error_handlers(app: FastAPI) -> None:
    """Map DomainError, request validation and routing misses onto the envelope. Other exceptions are
    deliberately not handled: they propagate and become the server's ordinary 500."""
    app.add_exception_handler(DomainError, _domain_error)
    app.add_exception_handler(RequestValidationError, _request_validation)
    app.add_exception_handler(StarletteHTTPException, _http_exception)


ERROR_RESPONSES_READ: dict[int | str, dict[str, Any]] = {
    404: {"model": ErrorEnvelope, "description": "not_found: no such aggregate or item, or not visible to you"},
    422: {"model": ErrorEnvelope, "description": "validation_failed"},
}
ERROR_RESPONSES_WRITE: dict[int | str, dict[str, Any]] = {
    403: {"model": ErrorEnvelope, "description": "field_not_writable: your role may not change a field or run this op"},
    404: {"model": ErrorEnvelope, "description": "not_found"},
    409: {
        "model": ErrorEnvelope,
        "description": "version_conflict (details.current_items holds every touched item), "
        "transition_not_allowed, idempotency_mismatch, turn_in_progress",
    },
    422: {"model": ErrorEnvelope, "description": "validation_failed, guard_failed, ref_broken"},
    428: {"model": ErrorEnvelope, "description": "version_required: this op is strict; send base_version"},
    503: {"model": ErrorEnvelope, "description": "dependency_unavailable (retryable)"},
}
