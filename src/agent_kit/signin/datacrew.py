"""The datacrew.space browser sign-in provider: a person opens the app, is sent to the organisation's sign-in, comes
back with a one-time handoff token, and gets the app's own session cookie. Chosen with `APP_SIGNIN=datacrew`.

The flow (the issuer's side is `GET {sso_url}?state=S`, which answers 302 to `{audience}/auth/datacrew?token=T&state=S`):

1. `GET /auth/datacrew/start?next=PATH` makes a random `state`, keeps it with the safe return path in a short-lived
   signed `__Host-` cookie in THIS browser, and redirects to the issuer with the state.
2. `GET /auth/datacrew?token=T&state=S` checks, in this order and stopping at the first failure: the state equals the
   one in this browser's cookie (so a handoff someone else started cannot sign anyone into their account); the token
   (RS256 only, the issuer's key set from crew-auth, issuer, audience, resource, expiry, all required claims, an
   immutable `user_id` that is not an email); and that the token's `jti` has not been used. Then it sets the session
   cookie, clears the state cookie, and redirects (303) to the return path at once, so the token is never on a page
   the person can see, in history or in a Referer.
3. `POST /auth/signout` clears the cookies. `GET /auth/session` tells the page whether it is signed in and where to go.

Why the handoff is checked here and not by crew-auth's `Verifier`: the verifier takes API credentials and access
tokens, and refuses a bare token that is not `typ: at+jwt` on purpose, because an SSO handoff token shares the issuer's
signing key and must not pass as an API credential. So this module checks the handoff's own claims with PyJWT, pinned
to RS256, and takes the key set from crew-auth (`agent_kit.signin.keys`).

Single use, and why it is kept in the store. The `jti` is recorded as a tiny aggregate in the store the app already
has (one compare-and-swap create), which SQLite, Postgres and MongoDB all provide: the first callback to create it
wins, every other one gets a version conflict. That holds across workers and restarts without a second storage
system, and the record outlives the token (it is never deleted, so it is kept far past the token's expiry). The state
cookie is the second lock: a captured handoff URL is useless in any other browser, since that browser holds no
matching state. The cookie alone could not make the token single use (a browser can replay its own cookie copy) and
the store alone would let anyone who captured a URL burn the person's one-time token first, so both are checked,
state first.

Settings (deployment settings, never code; see `agent_kit.signin.settings`): APP_SIGNIN_ISSUER, APP_SIGNIN_JWKS_URL,
APP_SIGNIN_SSO_URL, APP_SIGNIN_AUDIENCE (this app's own origin, which is also what the issuer uses as the audience),
APP_SIGNIN_RESOURCE (the app's name to the issuer; no default), APP_SIGNIN_SESSION_SECONDS (default and at most 12
hours), APP_SIGNIN_COOKIE_KEY and APP_SIGNIN_COOKIE_KEY_PREVIOUS.

The invitation is checked by the issuer only when a person signs in, so a session is an absolute 12 hours at most and
is never renewed while in use; removing someone takes effect when their cookie runs out. Sign-out clears the
browser's cookie but cannot recall a copy of it.
"""

from __future__ import annotations

import hashlib
import hmac
import html
import re
import secrets
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import jwt
from fastapi import APIRouter, Query, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from agent_kit.identity import Identity, IdentityRejectedError, require_stable_id
from agent_kit.signin.cookies import (
    NO_STORE_HEADERS,
    CookieSigner,
    SignedCookie,
    hide_query_values_in_access_log,
    origin_allows,
    safe_next,
)
from agent_kit.signin.keys import CrewAuthKeys, KeySetUnavailableError, UnknownKeyError
from agent_kit.signin.port import BrowserSignIn, SignInConfigError
from agent_kit.signin.settings import SignInSettings
from domain_state.errors import VersionConflictError
from domain_state.ports import Commit, Store

MAX_SESSION_SECONDS = 12 * 3600
DEFAULT_SESSION_SECONDS = MAX_SESSION_SECONDS
MIN_SESSION_SECONDS = 60
STATE_SECONDS = 600
MAX_HANDOFF_SECONDS = 300
"""The longest remaining life a handoff token may have. The issuer's lasts two minutes; anything much longer is not one."""
CLOCK_LEEWAY_SECONDS = 10
MAX_TOKEN_LENGTH = 8192
STATE_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,256}$")
"""What the issuer accepts as a caller's `state`; a value outside it is refused here before anything else."""
SESSION_COOKIE = "__Host-app_session"
STATE_COOKIE = "__Host-app_state"
SESSION_PURPOSE = "signin-session"
STATE_PURPOSE = "signin-state"
JTI_TYPE = "signin_jti"
JTI_SCOPE = "signin@handoff"
"""A scope with an `@`: `require_stable_id` refuses a user id that has one, so no person's scope can be this one."""
LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
START_PATH = "/auth/datacrew/start"
CALLBACK_PATH = "/auth/datacrew"
SIGNOUT_PATH = "/auth/signout"
SESSION_PATH = "/auth/session"
ACCOUNT_NOTE = "This app is invite-only. If you should have access, ask whoever runs it to add you."
PAGE_HEADERS = {
    **NO_STORE_HEADERS,
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'",
    "X-Content-Type-Options": "nosniff",
}


class HandoffRejectedError(Exception):
    """The handoff token is not acceptable. The message is a short reason code, never the token or a claim."""


class KeySet(Protocol):
    async def signing_key(self, token: str) -> Any: ...


@dataclass(frozen=True)
class DatacrewConfig:
    issuer: str
    jwks_url: str
    sso_url: str
    audience: str
    resource: str
    session_seconds: int = DEFAULT_SESSION_SECONDS


@dataclass(frozen=True)
class Handoff:
    user_id: str
    jti: str
    exp: int


def _is_loopback(url: str) -> bool:
    return (urlsplit(url).hostname or "") in LOOPBACK_HOSTS


def _url_problem(name: str, value: str | None, *, origin_only: bool = False) -> str | None:
    if not value:
        return f"{name} is required when APP_SIGNIN=datacrew"
    parts = urlsplit(value)
    if (
        parts.scheme not in ("https", "http")
        or not parts.hostname
        or parts.username
        or parts.password
        or parts.fragment
    ):
        return f"{name} must be an https URL"
    if parts.scheme == "http" and not _is_loopback(value):
        return f"{name} must be https (http is only for localhost)"
    if origin_only and (parts.path not in ("", "/") or parts.query):
        return f"{name} must be an origin (scheme and host), with no path"
    return None


def _seconds(raw: str | None) -> tuple[int, str | None]:
    if not raw:
        return DEFAULT_SESSION_SECONDS, None
    try:
        seconds = int(raw)
    except ValueError:
        return 0, "APP_SIGNIN_SESSION_SECONDS must be a whole number of seconds"
    if not MIN_SESSION_SECONDS <= seconds <= MAX_SESSION_SECONDS:
        return 0, (
            f"APP_SIGNIN_SESSION_SECONDS must be between {MIN_SESSION_SECONDS} and {MAX_SESSION_SECONDS} "
            "(the invitation is only checked at sign-in, so a session may not outlive 12 hours)"
        )
    return seconds, None


def config_from(settings: SignInSettings) -> DatacrewConfig:
    """The provider's config, or a `SignInConfigError` listing every setting at fault."""
    options = settings.options
    seconds, seconds_problem = _seconds(options.get("session_seconds"))
    checks = (
        None if options.get("issuer") else "APP_SIGNIN_ISSUER is required when APP_SIGNIN=datacrew",
        None if options.get("resource") else "APP_SIGNIN_RESOURCE is required when APP_SIGNIN=datacrew",
        _url_problem("APP_SIGNIN_JWKS_URL", options.get("jwks_url")),
        _url_problem("APP_SIGNIN_SSO_URL", options.get("sso_url")),
        _url_problem("APP_SIGNIN_AUDIENCE", options.get("audience"), origin_only=True),
        seconds_problem,
    )
    found = [problem for problem in checks if problem]
    if found:
        raise SignInConfigError(*found)
    audience = urlsplit(options["audience"])
    return DatacrewConfig(
        issuer=options["issuer"],
        jwks_url=options["jwks_url"],
        sso_url=options["sso_url"],
        audience=f"{audience.scheme}://{audience.netloc.lower()}",
        resource=options["resource"],
        session_seconds=seconds,
    )


def _page(status: int, title: str, message: str, *, href: str = "/", action: str = "Back") -> HTMLResponse:
    body = (
        '<!doctype html><html lang="en"><head><meta charset="utf-8" />'
        '<meta name="viewport" content="width=device-width, initial-scale=1" />'
        f"<title>{html.escape(title)}</title></head>"
        f"<body><main><h1>{html.escape(title)}</h1><p>{html.escape(message)}</p>"
        f'<a href="{html.escape(href, quote=True)}">{html.escape(action)}</a></main></body></html>'
    )
    return HTMLResponse(body, status_code=status, headers=PAGE_HEADERS)


class DatacrewSignIn(BrowserSignIn):
    def __init__(
        self,
        config: DatacrewConfig,
        signer: CookieSigner,
        *,
        keys: KeySet | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.config = config
        self._clock = clock
        self._keys: KeySet = keys or CrewAuthKeys(config.jwks_url)
        self._session = SignedCookie(SESSION_COOKIE, signer, purpose=SESSION_PURPOSE, max_age=config.session_seconds)
        self._state = SignedCookie(STATE_COOKIE, signer, purpose=STATE_PURPOSE, max_age=STATE_SECONDS)
        hide_query_values_in_access_log(("token", "state"))

    # ---- the port ----

    def session_identity(self, request: Request) -> Identity | None:
        claims = self._session.read(request)
        if claims is None:
            return None
        try:
            user_id = require_stable_id(claims.get("user_id"))
        except IdentityRejectedError:
            return None
        return Identity(actor_id=user_id, scope=user_id)

    def allows_cookie_write(self, request: Request) -> bool:
        return origin_allows(request, self.config.audience)

    def production_problems(self) -> list[str]:
        found = []
        for name, url in (
            ("APP_SIGNIN_AUDIENCE", self.config.audience),
            ("APP_SIGNIN_ISSUER", self.config.issuer),
            ("APP_SIGNIN_JWKS_URL", self.config.jwks_url),
            ("APP_SIGNIN_SSO_URL", self.config.sso_url),
        ):
            if urlsplit(url).scheme != "https" or _is_loopback(url):
                found.append(f"{name} must be an https URL on a real host (http and localhost are for tests only)")
        return found

    # ---- verifying a handoff ----

    async def verify_handoff(self, token: str) -> Handoff:
        """May fetch the key set (off the event loop, never the shared threadpool: see `agent_kit.signin.keys`).
        Raises `HandoffRejectedError` or `KeySetUnavailableError`."""
        cfg = self.config
        try:
            key = await self._keys.signing_key(token)
        except UnknownKeyError as err:
            raise HandoffRejectedError("no key for this token") from err
        try:
            claims = jwt.decode(
                token,
                key,
                algorithms=["RS256"],
                audience=cfg.audience,
                issuer=cfg.issuer,
                leeway=CLOCK_LEEWAY_SECONDS,
                options={"require": ["exp", "iss", "aud", "jti"]},
            )
        except jwt.PyJWTError as err:
            raise HandoffRejectedError(type(err).__name__) from err
        if claims.get("resource") != cfg.resource:
            raise HandoffRejectedError("wrong resource")
        jti = claims["jti"]
        if not isinstance(jti, str) or not jti or len(jti) > 256:
            raise HandoffRejectedError("bad jti")
        exp = claims["exp"]
        if isinstance(exp, bool) or not isinstance(exp, int | float) or exp - self._clock() > MAX_HANDOFF_SECONDS:
            raise HandoffRejectedError("lifetime too long")
        try:
            user_id = require_stable_id(claims.get("user_id"))  # `sub` is the email today and is never read
        except IdentityRejectedError as err:
            raise HandoffRejectedError("no usable user_id") from err
        return Handoff(user_id=user_id, jti=jti, exp=int(exp))

    async def claim(self, store: Store, handoff: Handoff) -> bool:
        """Record the handoff as used. True for the one caller that created the record, False for every other."""
        digest = hashlib.sha256(f"{self.config.issuer}\0{handoff.jti}".encode()).hexdigest()
        try:
            await store.commit(
                Commit(
                    aggregate_id=f"jti:{digest[:48]}",
                    aggregate_type=JTI_TYPE,
                    scope_id=JTI_SCOPE,
                    expected_version=None,
                    new_version=1,
                    state={"exp": handoff.exp},
                    frames=[],
                    op_record=None,
                )
            )
        except VersionConflictError:
            return False
        return True

    # ---- the routes ----

    def routes(self, store: Store, *, on_refusal: Callable[[str], Awaitable[None]] | None = None) -> APIRouter:
        router = APIRouter()
        cfg = self.config

        def done(response: Response) -> Response:
            """Every sign-in response: not cached, no Referer, and the one-time state cookie gone."""
            response.headers.update(NO_STORE_HEADERS)
            self._state.clear(response)
            return response

        async def refuse(status: int, reason: str, title: str, message: str, *, again: bool = True) -> Response:
            if on_refusal is not None:
                await on_refusal(reason)
            page = _page(
                status, title, message, href=START_PATH if again else "/", action="Try again" if again else "Back"
            )
            return done(page)

        @router.get(START_PATH, include_in_schema=False)
        async def start(return_to: str | None = Query(None, alias="next", max_length=4000)) -> Response:
            state = secrets.token_urlsafe(32)
            parts = urlsplit(cfg.sso_url)
            query = urlencode([*parse_qsl(parts.query), ("state", state)])
            response = RedirectResponse(urlunsplit(parts._replace(query=query)), status_code=302)
            response.headers.update(NO_STORE_HEADERS)
            self._state.set(response, {"state": state, "next": safe_next(return_to)})
            return response

        @router.get(CALLBACK_PATH, include_in_schema=False)
        async def callback(
            request: Request,
            token: str | None = Query(None, max_length=MAX_TOKEN_LENGTH + 1),
            state: str | None = Query(None, max_length=300),
            error: str | None = Query(None, max_length=200),
        ) -> Response:
            if error is not None:
                return done(_page(403, "You do not have access", ACCOUNT_NOTE))
            cookie = self._state.read(request)
            expected = cookie.get("state") if cookie else None
            if (
                not isinstance(expected, str)
                or not state
                or not STATE_PATTERN.fullmatch(state)
                or not hmac.compare_digest(expected.encode(), state.encode())
            ):
                return await refuse(
                    400, "state", "Sign-in could not be completed",
                    "This sign-in was not started in this browser, or it took too long. Start it again here.",
                )  # fmt: skip
            if not token or len(token) > MAX_TOKEN_LENGTH:
                return await refuse(
                    400, "token", "Sign-in could not be completed", "The sign-in did not bring a token."
                )
            try:
                handoff = await self.verify_handoff(token)
            except KeySetUnavailableError:
                return await refuse(
                    503, "keys", "Sign-in is unavailable", "The sign-in service could not be reached. Try again soon."
                )
            except HandoffRejectedError as err:
                return await refuse(401, str(err), "Sign-in could not be completed", "That sign-in is not valid here.")
            if not await self.claim(store, handoff):
                return await refuse(401, "replay", "Sign-in could not be completed", "That sign-in was already used.")
            response = RedirectResponse(safe_next(cookie.get("next") if cookie else None), status_code=303)
            self._session.set(response, {"user_id": handoff.user_id})
            return done(response)

        @router.post(SIGNOUT_PATH, include_in_schema=False)
        async def sign_out(request: Request) -> Response:
            if not origin_allows(request, cfg.audience):
                return done(JSONResponse({"detail": "sign-out must come from this site"}, status_code=403))
            response = Response(status_code=204)
            self._session.clear(response)
            return done(response)

        @router.get(SESSION_PATH, include_in_schema=False)
        async def session_info(request: Request) -> JSONResponse:
            claims = self._session.read(request)
            signed_in = self.session_identity(request) is not None
            return JSONResponse(
                {
                    "signed_in": signed_in,
                    "expires_at": int(claims["exp"]) if signed_in and claims else None,
                    "start_url": START_PATH,
                    "sign_out_url": SIGNOUT_PATH,
                },
                headers=NO_STORE_HEADERS,
            )

        return router


def build(settings: SignInSettings) -> DatacrewSignIn:
    """The entry point of the group `agent_kit.signin`."""
    problems = []
    key = settings.key.get_secret_value() if settings.key is not None else None
    if not key:
        problems.append("APP_SIGNIN_COOKIE_KEY is required when APP_SIGNIN=datacrew")
    try:
        config = config_from(settings)
    except SignInConfigError as err:
        raise SignInConfigError(*problems, *err.problems) from err
    if problems or key is None:
        raise SignInConfigError(*problems)
    previous = settings.key_previous.get_secret_value() if settings.key_previous is not None else None
    return DatacrewSignIn(config, CookieSigner(key, previous=previous))
