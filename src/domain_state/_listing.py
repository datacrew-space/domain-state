"""Cursor and summary helpers for `DomainService.list_own` (not public API).

The cursor is opaque base64url JSON: the position of the last row (`updated_at`, `id`) and a short digest of
who it was issued to and for which kind. The digest is not a signature and is not what keeps callers apart: the
store query always filters by the caller's own id, so a cursor can only ever move a position inside the caller's
own rows. The digest exists so a cursor carried between callers or kinds is refused with a clear 422 instead of
silently paging from somewhere meaningless.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel

from domain_state.errors import ValidationFailedError
from domain_state.ports import ListPosition

MAX_CURSOR_LENGTH = 300
"""A cursor longer than this is refused before it is decoded."""
MAX_SUMMARY_BYTES = 2048
"""A summary is a few labels for a list row; the JSON of one over this size is an app bug and is refused."""


MIN_CURSOR_YEAR, MAX_CURSOR_YEAR = 1970, 9000
"""A cursor position outside these years (in UTC) was not issued by this service and is refused."""


class ListSummaryError(ValueError):
    """An app's `listable(summary=...)` failed or returned something unusable for one row. The list degrades that
    row to no summary (and logs this) instead of failing the page."""


class ListSummaryWarning(UserWarning):
    """Issued by `list_own` for a row it listed with no summary because `ListSummaryError` was raised for it."""


class ListSummaryTooLargeError(ListSummaryError):
    """An app's `listable(summary=...)` returned more than `MAX_SUMMARY_BYTES` of JSON for one row."""


def _binding(owner_id: str, type_name: str) -> str:
    return hashlib.sha256(f"{owner_id}\x00{type_name}".encode()).hexdigest()[:16]


def _bad_cursor() -> ValidationFailedError:
    return ValidationFailedError(
        "cursor is not valid for this request",
        field="cursor",
        hint="Use the next_cursor of the previous page of this same list, or omit cursor to start over.",
    )


def encode_cursor(position: ListPosition, owner_id: str, type_name: str) -> str:
    body = {"t": position.updated_at.isoformat(), "i": position.id, "b": _binding(owner_id, type_name)}
    return base64.urlsafe_b64encode(json.dumps(body, separators=(",", ":")).encode()).decode().rstrip("=")


def decode_cursor(cursor: str, owner_id: str, type_name: str) -> ListPosition:
    """The position a cursor stands for, or `ValidationFailedError` (field `cursor`) for anything that is not a
    cursor this caller was given for this kind. Every failure gives the same error."""
    if not cursor or len(cursor) > MAX_CURSOR_LENGTH:
        raise _bad_cursor()
    try:
        body = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
        updated_at = datetime.fromisoformat(body["t"])
        if not MIN_CURSOR_YEAR <= updated_at.astimezone(UTC).year <= MAX_CURSOR_YEAR:
            raise _bad_cursor()
        position = ListPosition(updated_at=updated_at, id=body["i"])
        binding = body["b"]
    except (binascii.Error, OverflowError, ValueError, KeyError, TypeError, UnicodeDecodeError) as err:
        raise _bad_cursor() from err
    if updated_at.tzinfo is None or binding != _binding(owner_id, type_name):
        raise _bad_cursor()
    return position


def summarize(summary: Any, state: dict[str, Any]) -> dict[str, Any]:
    """Run an app's summary hook on one aggregate's state and return JSON-ready labels, or raise `ListSummaryError`."""
    if summary is None:
        return {}
    try:
        result = summary(state)
    except (TypeError, ValueError, LookupError, AttributeError) as err:
        raise ListSummaryError(f"the list summary hook failed: {type(err).__name__}: {err}") from err
    value = result.model_dump(mode="json") if isinstance(result, BaseModel) else result
    if not isinstance(value, dict):
        raise ListSummaryError(
            f"a listable summary must return a dict or a pydantic model, got {type(result).__name__}"
        )
    encoded = json.dumps(value, default=str)
    if len(encoded.encode()) > MAX_SUMMARY_BYTES:
        raise ListSummaryTooLargeError(f"a list summary is over {MAX_SUMMARY_BYTES} bytes of JSON; keep it to labels")
    return value
