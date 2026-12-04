"""The built-in identity provider, for development and tests: a test issuer that signs tokens with a key it made at
start and publishes the public half as a key set. No account, no network beyond this machine's loopback.

Tokens are verified by crew-auth, as a real deployment's issuer is (RS256, a pinned issuer and audience, a required
expiry, `typ: at+jwt`), so what passes here passes the same rules elsewhere. This module signs; it never verifies.
It reaches crew-auth through a key-set URL, so the issuer also serves its key set on a private loopback port. It is
not for production: its minting route is open to local callers, and its key lives only as long as the process.
"""

from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from collections.abc import Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import jwt
from crew_auth import IssuerConfig, TokenInvalidError, TrustStoreUnavailableError, Verifier
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from agent_kit.identity.port import (
    Identity,
    IdentityProvider,
    IdentityRejectedError,
    IdentityUnavailableError,
    require_stable_id,
)

logger = logging.getLogger(__name__)

DEFAULT_ISSUER = "urn:app:local-issuer"
DEFAULT_AUDIENCE = "app-local"
TOKEN_TYPE = "at+jwt"
DEFAULT_TTL_SECONDS = 3600
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
"""Both the connection's address and the `Host` header's name must be one of these."""
TENANT_CLAIM = "tenant"
"""Optional: a tenancy shared by several subjects (a person and the agent credentials made for them). Without it
the scope is the subject. Never an email."""
VIEWER_CLAIM = "viewer"
"""Optional, true only as the boolean `true`: the token grants read access only."""
KEY_SET_PATH = "/jwks.json"


class LocalIssuer:
    """Signs tokens and publishes the key set that verifies them."""

    def __init__(self, *, issuer: str = DEFAULT_ISSUER, audience: str = DEFAULT_AUDIENCE) -> None:
        self.issuer = issuer
        self.audience = audience
        self._key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.key_id = uuid.uuid4().hex
        jwk: dict[str, Any] = jwt.algorithms.RSAAlgorithm.to_jwk(self._key.public_key(), as_dict=True)
        jwk.update({"kid": self.key_id, "use": "sig", "alg": "RS256"})
        self._jwks = {"keys": [jwk]}

    def jwks(self) -> dict[str, Any]:
        """The public key set, in the shape an issuer publishes at its key-set URL."""
        return self._jwks

    def sign(self, claims: Mapping[str, Any], *, headers: Mapping[str, Any] | None = None) -> str:
        """`claims` signed with this issuer's key, exactly as given. The header defaults to this key's id and
        `typ: at+jwt`; `headers` override it. `mint` is the usual way; this is for a caller that must shape a token
        `mint` would not make (a test of what a verifier refuses)."""
        head = {"kid": self.key_id, "typ": TOKEN_TYPE, **(headers or {})}
        return jwt.encode(dict(claims), self._key, algorithm="RS256", headers=head)

    def mint(
        self,
        *,
        subject: str,
        tenant: str | None = None,
        agent: bool = False,
        viewer: bool = False,
        ttl_seconds: int = DEFAULT_TTL_SECONDS,
        extra_claims: dict[str, Any] | None = None,
    ) -> str:
        """A signed access token for `subject`. It acts in tenancy `tenant` when one is given, else in its own
        (the scope is the subject). `extra_claims` are added as they are."""
        now = int(time.time())
        claims: dict[str, Any] = {
            "iss": self.issuer,
            "aud": self.audience,
            "sub": subject,
            "jti": uuid.uuid4().hex,
            "iat": now,
            "exp": now + ttl_seconds,
            "agent": agent,
            VIEWER_CLAIM: viewer,
        }
        if tenant is not None:
            claims[TENANT_CLAIM] = tenant
        claims.update(extra_claims or {})
        return self.sign(claims)


class _KeySetServer:
    """Serves one issuer's key set on a free port of the loopback interface, for crew-auth to fetch."""

    def __init__(self, issuer: LocalIssuer) -> None:
        body = json.dumps(issuer.jwks()).encode()

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802 (the name http.server dispatches on)
                if self.path != KEY_SET_PATH:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002 (the base class's signature)
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, name="local-key-set", daemon=True)
        self._thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_port}{KEY_SET_PATH}"

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


class LocalIdentity(IdentityProvider):
    def __init__(self, issuer: LocalIssuer) -> None:
        logger.warning(
            "local sign-in is active: it is for development and tests only, because anyone who can reach this "
            "machine's loopback address can get a token; set APP_AUTH to a real provider for a deployment"
        )
        self.issuer = issuer
        self._key_set = _KeySetServer(issuer)
        # Local tokens carry no email, so the entry accepts a subject without one; `require_stable_id` still refuses
        # an email-like id, which is the rule that matters.
        trusted = IssuerConfig(
            issuer=issuer.issuer, jwks_url=self._key_set.url, audience=issuer.audience, allow_email_subject=True
        )
        self._verifier = Verifier([trusted])

    def close(self) -> None:
        """Stop serving the key set. The provider cannot verify afterwards."""
        self._key_set.close()

    def authenticate(self, token: str) -> Identity:
        try:
            claims = self._verifier.verify(token)
        except TrustStoreUnavailableError as err:
            raise IdentityUnavailableError("the local key set could not be fetched") from err
        except TokenInvalidError as err:
            raise IdentityRejectedError("token failed verification") from err
        actor_id = require_stable_id(claims.sub)
        scope = require_stable_id(claims.raw[TENANT_CLAIM]) if TENANT_CLAIM in claims.raw else actor_id
        return Identity(
            actor_id=actor_id,
            scope=scope,
            agent=claims.raw.get("agent") is True,
            viewer=claims.raw.get(VIEWER_CLAIM) is True,
        )

    def routes(self) -> APIRouter:
        router = APIRouter()

        @router.get("/local/jwks.json", include_in_schema=False)
        def jwks() -> dict[str, Any]:
            return self.issuer.jwks()

        @router.post("/local/token", include_in_schema=False)
        def token(body: TokenRequest, request: Request) -> dict[str, str]:
            if not _is_local(request):
                logger.warning("refused a local token request that did not come from this machine")
                raise HTTPException(
                    status_code=403,
                    detail="local sign-in is for callers on this machine, addressed by a loopback name, only",
                )
            return {
                "access_token": self.issuer.mint(subject=body.subject, tenant=body.tenant, agent=body.agent),
                "token_type": "Bearer",
            }

        return router


class TokenRequest(BaseModel):
    subject: str = Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9_.-]+$")
    tenant: str | None = Field(default=None, min_length=1, max_length=100, pattern=r"^[A-Za-z0-9_.-]+$")
    agent: bool = False


def _host_name(host_header: str) -> str:
    """The name part of a `Host` header: no port, no brackets around an IPv6 address."""
    if host_header.startswith("["):
        return host_header[1:].split("]", 1)[0]
    return host_header.rsplit(":", 1)[0] if host_header.count(":") == 1 else host_header


def _is_local(request: Request) -> bool:
    """True only for a direct connection from this machine, addressed by a loopback name. A forwarding header
    means a proxy is in front, and then the connection's address is the proxy's, not the caller's. The `Host`
    header must name loopback too: a page on another name that resolves to this machine (DNS rebinding) sends
    that name, and must not get a token."""
    if "x-forwarded-for" in request.headers or "forwarded" in request.headers:
        return False
    if _host_name(request.headers.get("host", "")).lower() not in _LOOPBACK_HOSTS:
        return False
    return request.client is not None and request.client.host in _LOOPBACK_HOSTS


def build(options: Mapping[str, str]) -> LocalIdentity:
    return LocalIdentity(
        LocalIssuer(issuer=options.get("issuer", DEFAULT_ISSUER), audience=options.get("audience", DEFAULT_AUDIENCE))
    )
