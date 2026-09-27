"""Fractional order keys (R3): a move rewrites one item's key, never its siblings'.

Keys are base-36 digit strings compared lexicographically and never ending in "0", so there is always
room between two keys. Appends take the next leading digit, so keys stay short for typical lists.
"""

from __future__ import annotations

DIGITS = "0123456789abcdefghijklmnopqrstuvwxyz"
_BASE = len(DIGITS)


def key_between(a: str, b: str | None) -> str:
    """A key strictly between `a` ("" = start) and `b` (None = end)."""
    if b is not None and not a < b:
        raise ValueError(f"order keys out of order: {a!r} >= {b!r}")
    if b is None:
        return _after(a)
    return _midpoint(a, b)


def _after(a: str) -> str:
    if a == "":
        return "i"
    i = DIGITS.index(a[0])
    if i < _BASE - 1:
        return DIGITS[i + 1]
    return "z" + _after(a[1:])


def _midpoint(a: str, b: str | None) -> str:
    if b is not None:
        n = 0
        while n < len(b) and (a[n] if n < len(a) else "0") == b[n]:
            n += 1
        if n > 0:
            return b[:n] + _midpoint(a[n:], b[n:])
    da = DIGITS.index(a[0]) if a else 0
    db = DIGITS.index(b[0]) if b is not None else _BASE
    if db - da > 1:
        return DIGITS[(da + db) // 2]
    if b is not None and len(b) > 1:
        return b[0]
    return DIGITS[da] + _midpoint(a[1:], None)
