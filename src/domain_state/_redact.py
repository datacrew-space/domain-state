"""Scrub credential-shaped text out of a consumer's exception message before it is stored or returned.

An outbox handler's exception text lands in `outbox.last_error` (kept indefinitely in dead letters) and in the
write's warnings. HTTP clients routinely put the request URL, and sometimes the headers, into their exception
messages, so the text can carry URL userinfo, a query-string token, a bearer token or an API key. This keeps
what failed (scheme, host, path, exception type) and drops the values. It is a backstop, not a guarantee: a
handler should still not raise with secrets in its message.
"""

from __future__ import annotations

import re

MAX_ERROR_CHARS = 1_000
"""Longest failure text stored or returned; longer text is cut and marked."""

_REDACTED = "[redacted]"

_SECRET_NAME = r"[A-Za-z0-9_.-]*(?:token|secret|passw(?:or)?d|pwd|api[_-]?key|apikey|auth|credential|signature|sig|session|cookie)[A-Za-z0-9_.-]*"

_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # scheme://user:password@host -> scheme://[redacted]@host
    (re.compile(r"(?P<scheme>[A-Za-z][A-Za-z0-9+.-]*://)[^/\s@]+@"), rf"\g<scheme>{_REDACTED}@"),
    # Authorization schemes followed by a credential
    (re.compile(r"(?i)\b(?P<scheme>bearer|basic|token|digest)\s+[A-Za-z0-9._~+/=-]{6,}"), rf"\g<scheme> {_REDACTED}"),
    # JSON Web Tokens anywhere
    (re.compile(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]*"), _REDACTED),
    # name=value / "name": "value" / 'name': 'value' where the name looks like a secret
    (
        re.compile(rf"(?i)(?P<lead>['\"]?\b{_SECRET_NAME}['\"]?\s*[:=]\s*)(?P<q>['\"]?)[^\s'\",;&}}\]]+(?P=q)"),
        rf"\g<lead>\g<q>{_REDACTED}\g<q>",
    ),
)


def redact(text: str, *, limit: int = MAX_ERROR_CHARS) -> str:
    """`text` with credential-shaped values replaced by `[redacted]`, cut to `limit` characters."""
    for pattern, replacement in _PATTERNS:
        text = pattern.sub(replacement, text)
    if len(text) > limit:
        marker = f"... [{len(text) - limit} more chars]"
        text = text[: max(0, limit - len(marker))] + marker
    return text
