"""A fake issuer (its own RSA key, its key set, its handoff tokens) and a small app wired to the DataCrew sign-in
module, for the sign-in tests. Nothing here talks to datacrew.space."""

from __future__ import annotations

import re
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Annotated, Any
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
from agent_kit.signin import (
    CookieSigner,
    KeySetUnavailableError,
    SignInSettings,
    UnknownKeyError,
    cookie_principal_dependency,
)
from agent_kit.signin.datacrew import DatacrewSignIn, config_from
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import Depends, FastAPI, HTTPException
from pydantic import SecretStr

from agent_kit.identity import LocalIdentity, LocalIssuer, ScopedPrincipal
from domain_state.ports import Store
from domain_state.stores.memory import InMemoryStore

ORIGIN = "https://notes.example"
ISSUER = "https://datacrew.example"
COOKIE_KEY = "c" * 48
RESOURCE = "notes"
SESSION_COOKIE = "__Host-app_session"
STATE_COOKIE = "__Host-app_state"
SESSION_PURPOSE = "signin-session"
STATE_PURPOSE = "signin-state"


def new_key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


_ISSUER_KEY = new_key()
"""One key for every fake issuer in the run: generating an RSA key is the slow part of a test."""


class FakeIssuer:
    """Mints handoff tokens the way the organisation's sign-in does: RS256, two minutes, `sub` an email, an immutable
    `user_id`, a unique `jti`, the resource name."""

    def __init__(self, audience: str = ORIGIN, issuer: str = ISSUER) -> None:
        self.audience, self.issuer = audience, issuer
        self.key = _ISSUER_KEY
        self.kid = uuid.uuid4().hex
        jwk = jwt.algorithms.RSAAlgorithm.to_jwk(self.key.public_key(), as_dict=True)
        jwk.update({"kid": self.kid, "use": "sig", "alg": "RS256"})
        self.jwks = {"keys": [jwk]}

    def claims(self, user_id: str | None = "u-ada", **override: Any) -> dict[str, Any]:
        now = int(time.time())
        claims: dict[str, Any] = {
            "iss": self.issuer,
            "aud": self.audience,
            "resource": RESOURCE,
            "sub": f"{user_id}@example.org",
            "user_id": user_id,
            "jti": uuid.uuid4().hex,
            "iat": now,
            "exp": now + 120,
        }
        claims.update(override)
        return {k: v for k, v in claims.items() if v is not GONE}

    def mint(self, user_id: str | None = "u-ada", *, key=None, algorithm="RS256", kid="", **override: Any) -> str:
        return jwt.encode(
            self.claims(user_id, **override),
            key if key is not None else self.key,
            algorithm=algorithm,
            headers={"kid": kid or self.kid},
        )


GONE = object()
"""Pass as a claim's value to leave that claim out."""


class StaticKeys:
    """The module's key-set client, answering from a `FakeIssuer` with no network."""

    def __init__(self, issuer: FakeIssuer) -> None:
        self.keys = jwt.PyJWKSet.from_dict(issuer.jwks)
        self.down = False

    async def signing_key(self, token: str):
        if self.down:
            raise KeySetUnavailableError("down")
        try:
            kid = jwt.get_unverified_header(token).get("kid")
        except jwt.PyJWTError as err:
            raise UnknownKeyError("no readable header") from err
        for key in self.keys.keys:
            if key.key_id == kid:
                return key
        raise UnknownKeyError("no such key")


def signin_settings(audience: str = ORIGIN, **extra: str) -> SignInSettings:
    options = {
        "issuer": ISSUER,
        "jwks_url": f"{ISSUER}/.well-known/jwks.json",
        "sso_url": f"{ISSUER}/api/sso/notes",
        "audience": audience,
        "resource": RESOURCE,
        **extra,
    }
    return SignInSettings(name="datacrew", options=options, key=SecretStr(COOKIE_KEY))


def make_signin(settings: SignInSettings, issuer: FakeIssuer | None = None, keys: Any = None) -> DatacrewSignIn:
    chosen = keys or StaticKeys(issuer or FakeIssuer(settings.options["audience"]))
    return DatacrewSignIn(config_from(settings), CookieSigner(COOKIE_KEY, previous=None), keys=chosen)


@dataclass
class Signin:
    app: FastAPI
    plugin: DatacrewSignIn
    issuer: FakeIssuer
    keys: Any
    local: LocalIssuer
    client: httpx.AsyncClient
    store: Store

    def bearer(self, subject: str = "u-ada", **kwargs: Any) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.local.mint(subject=subject, **kwargs)}"}

    async def sign_in(self, user_id: str = "u-ada", *, to: str | None = None, **override: Any) -> httpx.Response:
        """The whole handoff in this browser: start, then the issuer's return with a token for `user_id`."""
        started = await self.client.get("/auth/datacrew/start", params={"next": to} if to else {})
        assert started.status_code == 302, started.text
        state = parse_qs(urlsplit(started.headers["location"]).query)["state"][0]
        token = self.issuer.mint(user_id, **override)
        return await self.client.get("/auth/datacrew", params={"token": token, "state": state})

    def same_origin(self, **headers: str) -> dict[str, str]:
        return {"Origin": ORIGIN, "Sec-Fetch-Site": "same-origin", **headers}


def build_signed_app(
    store: Store | None = None,
    *,
    settings: SignInSettings | None = None,
    keys: Any = None,
    issuer: FakeIssuer | None = None,
    plugin: DatacrewSignIn | None = None,
) -> tuple[FastAPI, DatacrewSignIn, FakeIssuer, Any, LocalIssuer, Store]:
    """A small app: the sign-in routes, `/me`, and notes that each belong to the scope that wrote them."""
    config = settings or signin_settings()
    fake = issuer or FakeIssuer(config.options["audience"])
    chosen_keys = keys or StaticKeys(fake)
    chosen_store = store if store is not None else InMemoryStore()
    signin = plugin or make_signin(config, keys=chosen_keys)
    local = LocalIssuer()
    resolve = cookie_principal_dependency(LocalIdentity(local), signin, person_role="owner", agent_role="agent")
    caller = Annotated[ScopedPrincipal, Depends(resolve)]
    app = FastAPI()
    app.include_router(signin.routes(chosen_store))
    notes: dict[str, str] = {}

    @app.get("/me")
    async def me(principal: caller) -> dict[str, str]:
        return {"actor_id": principal.actor_id, "role": principal.role, "scope_id": principal.scope}

    @app.post("/notes")
    async def write(principal: caller) -> dict[str, str]:
        note_id = uuid.uuid4().hex
        notes[note_id] = principal.scope
        return {"id": note_id}

    @app.get("/notes/{note_id}")
    async def read(note_id: str, principal: caller) -> dict[str, str]:
        if notes.get(note_id) != principal.scope:
            raise HTTPException(status_code=404, detail="not found")
        return {"id": note_id}

    return app, signin, fake, chosen_keys, local, chosen_store


@asynccontextmanager
async def signed_app(
    store: Store | None = None, *, settings: SignInSettings | None = None, shared: Signin | None = None
) -> AsyncIterator[Signin]:
    """A running app. Pass `shared` (another running app) to make a second instance over the same store and the same
    issuer, as a second worker or a restart would be."""
    if shared is not None:
        used_store = store if store is not None else shared.store
        app, plugin, issuer, keys, local, used = build_signed_app(used_store, settings=settings, issuer=shared.issuer)
    else:
        app, plugin, issuer, keys, local, used = build_signed_app(store, settings=settings)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=ORIGIN) as client:
        yield Signin(app, plugin, issuer, keys, local, client, used)


def cookie_attributes(response: httpx.Response, name: str) -> dict[str, str]:
    """The attributes of the `Set-Cookie` that sets `name`, lower-cased (a flag maps to an empty string)."""
    for line in response.headers.get_list("set-cookie"):
        if line.startswith(f"{name}="):
            parts = [p.strip() for p in line.split(";")]
            return {p.split("=", 1)[0].lower(): (p.split("=", 1)[1] if "=" in p else "") for p in parts[1:]}
    raise AssertionError(f"no Set-Cookie for {name}: {response.headers.get_list('set-cookie')}")


def sets_cookie(response: httpx.Response, name: str) -> bool:
    return any(
        line.startswith(f"{name}=") and "Max-Age=0" not in line for line in response.headers.get_list("set-cookie")
    )


STATE_RE = re.compile(r"^[A-Za-z0-9_-]{1,256}$")
