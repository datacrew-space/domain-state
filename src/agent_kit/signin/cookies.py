"""Browser sign-in, the provider-neutral half: the signed cookie, return paths that cannot leave the site, the
same-origin rule for writes made with a cookie, and the access-log redaction.

The cookie holds the person's immutable user id and nothing else (the standard `exp`, `iat` and `aud` aside). It is
`__Host-` prefixed (Secure, Path=/, no Domain, so no sibling subdomain can set or shadow it), HttpOnly, SameSite=Lax
and signed with HMAC-SHA256 (key from the environment, an optional retired key for rotation). `Secure` is never
dropped, not even for a development server: browsers treat `http://localhost` as secure enough to store it.
"""

from __future__ import annotations

import logging  # noqa: TID251 (uvicorn's access logger is a stdlib logger; the filter must be one too)
import time
import unicodedata
from collections.abc import Callable, Iterable
from typing import Any
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit

import jwt
from fastapi import Request, Response

HOST_PREFIX = "__Host-"
MIN_COOKIE_KEY_LENGTH = 32
MAX_NEXT_LENGTH = 2000
MAX_COOKIE_LENGTH = 4096
NO_STORE_HEADERS = {"Cache-Control": "no-store", "Pragma": "no-cache", "Referrer-Policy": "no-referrer"}
"""For every response on the sign-in routes: nothing cached, and no Referer for whatever the page links to or loads."""


class CookieInvalidError(Exception):
    """A cookie value is forged, expired, made for another purpose, or not a cookie this app signed."""


class CookieSigner:
    """Signs and verifies short-lived cookie values (HS256 tokens pinned to that one algorithm). `purpose` is the
    audience, so a state cookie can never be replayed as a session cookie."""

    def __init__(self, key: str, *, previous: str | None = None, clock: Callable[[], float] = time.time) -> None:
        for value in (key, previous):
            if value is not None and len(value) < MIN_COOKIE_KEY_LENGTH:
                raise ValueError(f"a cookie key must be at least {MIN_COOKIE_KEY_LENGTH} characters")
        self._keys = [key] if previous is None else [key, previous]
        self._clock = clock

    def sign(self, purpose: str, claims: dict[str, Any], *, ttl: int) -> str:
        now = int(self._clock())
        return jwt.encode({**claims, "aud": purpose, "iat": now, "exp": now + ttl}, self._keys[0], algorithm="HS256")

    def verify(self, purpose: str, value: str) -> dict[str, Any]:
        """The claims, or `CookieInvalidError`. The current key is tried first, then the retired one."""
        if not isinstance(value, str) or not value or len(value) > MAX_COOKIE_LENGTH:
            raise CookieInvalidError("not a signed value")
        claims: dict[str, Any] | None = None
        for key in self._keys:
            try:
                claims = jwt.decode(
                    value,
                    key,
                    algorithms=["HS256"],
                    audience=purpose,
                    options={"require": ["exp", "iat", "aud"], "verify_exp": False, "verify_iat": False},
                )
                break
            except jwt.InvalidSignatureError:
                continue
            except jwt.PyJWTError as err:
                raise CookieInvalidError("not a valid signed value") from err
        if claims is None:
            raise CookieInvalidError("not signed with a key this app holds")
        exp = claims["exp"]
        if isinstance(exp, bool) or not isinstance(exp, int | float) or exp <= self._clock():
            raise CookieInvalidError("expired")
        return claims


class SignedCookie:
    """One `__Host-` cookie holding signed claims."""

    def __init__(self, name: str, signer: CookieSigner, *, purpose: str, max_age: int) -> None:
        if not name.startswith(HOST_PREFIX):
            raise ValueError("a sign-in cookie must be __Host- prefixed")
        self.name, self._signer, self._purpose, self.max_age = name, signer, purpose, max_age

    def set(self, response: Response, claims: dict[str, Any]) -> None:
        response.set_cookie(
            self.name,
            self._signer.sign(self._purpose, claims, ttl=self.max_age),
            max_age=self.max_age,
            path="/",
            secure=True,
            httponly=True,
            samesite="lax",
        )

    def read(self, request: Request) -> dict[str, Any] | None:
        raw = request.cookies.get(self.name)
        if not raw:
            return None
        try:
            return self._signer.verify(self._purpose, raw)
        except CookieInvalidError:
            return None

    def clear(self, response: Response) -> None:
        response.delete_cookie(self.name, path="/", secure=True, httponly=True, samesite="lax")


def safe_next(value: str | None, default: str = "/") -> str:
    """`value` if it is a path on this site (it may carry a query and a fragment), else `default`.

    Refused, because a browser could read them as another site: anything not starting with one `/`, a second `/` or
    a backslash right after it (`//host`, `/\\host`), any backslash or control character at all (and any whitespace
    in the text as given), a scheme, and a percent-escaped form of any of those (checked after one and two rounds of
    decoding, since a server or a proxy in front may decode again)."""
    if not isinstance(value, str) or not value or len(value) > MAX_NEXT_LENGTH or not value.startswith("/"):
        return default
    for form in (value, unquote(value), unquote(unquote(value))):
        path = form.split("?", 1)[0].split("#", 1)[0]
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F or ch == "\\" for ch in form):
            return default
        if form is value and any(ch.isspace() for ch in form):
            return default
        if unicodedata.normalize("NFKC", path).startswith("//") or path.startswith("//"):
            return default
        if not path.startswith("/"):
            return default
    parts = urlsplit(value)
    if parts.scheme or parts.netloc:
        return default
    return value


def origin_allows(request: Request, origin: str) -> bool:
    """Whether a request that carries a cookie came from this site's own pages. A browser says so in `Sec-Fetch-Site`
    (only `same-origin` passes) and in `Origin` (only `origin` itself passes); when both are sent both must agree, and
    when neither is sent the request is refused, since a browser always sends at least one on a write."""
    site = request.headers.get("sec-fetch-site")
    sent = request.headers.get("origin")
    if site is not None and site != "same-origin":
        return False
    if sent is not None and sent != origin:
        return False
    return site is not None or sent is not None


class QueryRedactingFilter(logging.Filter):
    """Hides the value of the named query parameters in uvicorn's access-log line (its third argument is the request
    path with the query), so a one-time sign-in token never reaches a log file. The parameter name stays."""

    def __init__(self, names: Iterable[str]) -> None:
        super().__init__()
        self.names = frozenset(names)

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 3 and isinstance(args[2], str) and "?" in args[2]:
            path, _, query = args[2].partition("?")
            query, hash_mark, fragment = query.partition("#")
            pairs = [(k, "REDACTED" if k in self.names else v) for k, v in parse_qsl(query, keep_blank_values=True)]
            redacted = f"{path}?{urlencode(pairs, safe='')}" + (f"#{fragment}" if hash_mark else "")
            record.args = (*args[:2], redacted, *args[3:])
        return True


def hide_query_values_in_access_log(names: Iterable[str]) -> None:
    """Install `QueryRedactingFilter` on uvicorn's access logger once. A proxy in front keeps its own log: that one is
    not ours to filter, which is why the token is also single use and lives for minutes."""
    access = logging.getLogger("uvicorn.access")
    wanted = frozenset(names)
    if not any(isinstance(f, QueryRedactingFilter) and f.names >= wanted for f in access.filters):
        access.addFilter(QueryRedactingFilter(wanted))
