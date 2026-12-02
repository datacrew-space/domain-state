"""The built-in identity provider, for development and tests: a test issuer that signs tokens with a key it made
at start and serves the public half as a key set. No account, no network.

It checks tokens the way a real deployment's issuer is checked (RS256, a pinned issuer and audience, a required
expiry, `typ: at+jwt`), so what passes here passes the same rules elsewhere. It is not for production: its
minting route is open to local callers, and its key lives only as long as the process.
"""

from __future__ import annotations

import logging
import time
import uuid
from typing import Any

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from app.identity import Identity, IdentityProvider, IdentityRejectedError, require_stable_id
from app.settings import Settings

logger = logging.getLogger(__name__)

DEFAULT_ISSUER = "urn:app:local-issuer"
DEFAULT_AUDIENCE = "app-local"
TOKEN_TYPE = "at+jwt"
DEFAULT_TTL_SECONDS = 3600
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
"""Both the connection's address and the `Host` header's name must be one of these."""
_REQUIRED_CLAIMS = ["exp", "iss", "aud", "sub", "jti"]
TENANT_CLAIM = "tenant"
"""Optional: a tenancy shared by several subjects (a person and the agent credentials made for them). Without it
the scope is the subject. Never an email."""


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

    def mint(
        self,
        *,
        subject: str,
        tenant: str | None = None,
        agent: bool = False,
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
        }
        if tenant is not None:
            claims[TENANT_CLAIM] = tenant
        claims.update(extra_claims or {})
        return jwt.encode(claims, self._key, algorithm="RS256", headers={"kid": self.key_id, "typ": TOKEN_TYPE})


class LocalIdentity(IdentityProvider):
    def __init__(self, issuer: LocalIssuer) -> None:
        logger.warning(
            "local sign-in is active: it is for development and tests only, because anyone who can reach this "
            "machine's loopback address can get a token; set APP_AUTH to a real provider for a deployment"
        )
        self.issuer = issuer
        self._keys = jwt.PyJWKSet.from_dict(issuer.jwks())

    def authenticate(self, token: str) -> Identity:
        try:
            header = jwt.get_unverified_header(token)
            if header.get("typ") != TOKEN_TYPE:
                raise IdentityRejectedError("not an access token")
            key = self._keys[header.get("kid", "")].key
            claims = jwt.decode(
                token,
                key,
                algorithms=["RS256"],
                audience=self.issuer.audience,
                issuer=self.issuer.issuer,
                options={"require": _REQUIRED_CLAIMS},
            )
        except (jwt.PyJWTError, KeyError) as err:
            raise IdentityRejectedError("token failed verification") from err
        actor_id = require_stable_id(claims["sub"])
        scope = require_stable_id(claims[TENANT_CLAIM]) if TENANT_CLAIM in claims else actor_id
        return Identity(actor_id=actor_id, scope=scope, agent=claims.get("agent") is True)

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


def build(settings: Settings) -> LocalIdentity:
    options = settings.auth_options
    return LocalIdentity(
        LocalIssuer(issuer=options.get("issuer", DEFAULT_ISSUER), audience=options.get("audience", DEFAULT_AUDIENCE))
    )
