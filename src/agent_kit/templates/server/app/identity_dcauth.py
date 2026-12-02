"""The `dc-auth` identity provider: verifies tokens with the dc-auth package, against an issuer the deployer
configures. This is the only module that imports dc_auth; it loads only when `APP_AUTH=dc-auth`, and only the
`dc-auth` extra installs the package. When the package is renamed, this file is the one place that changes.

Configuration (deployment settings, never code):

    APP_AUTH=dc-auth
    APP_AUTH_AUDIENCE=<the audience your tokens are issued for>          required
    APP_AUTH_ISSUER=<issuer>  APP_AUTH_JWKS_URL=<its key-set URL>         both, to trust an issuer you name;
                                                                          neither, for the package's built-in issuer
"""

from __future__ import annotations

import hashlib
import logging

from dc_auth import (
    IssuerConfig,
    IssuerConfigurationError,
    TokenInvalidError,
    TrustStoreUnavailableError,
    Verifier,
    datacrew_issuer,
)

from app.identity import (
    Identity,
    IdentityConfigError,
    IdentityProvider,
    IdentityRejectedError,
    IdentityUnavailableError,
)
from app.settings import Settings

logger = logging.getLogger(__name__)

AGENT_TOKEN_TYPE = "credential"


def _actor_id(user_id: str) -> str:
    """The id writes are attributed to. An issuer that identifies users by email would put an address in the
    audit trail, so an address is replaced by a stable digest of it."""
    if "@" in user_id:
        return "u-" + hashlib.sha256(user_id.lower().encode()).hexdigest()[:32]
    return user_id


class DcAuthIdentity(IdentityProvider):
    def __init__(self, verifier: Verifier) -> None:
        self._verifier = verifier

    def authenticate(self, token: str) -> Identity:
        try:
            claims = self._verifier.verify(token)
        except TrustStoreUnavailableError as err:
            raise IdentityUnavailableError("the issuer's keys could not be fetched") from err
        except TokenInvalidError as err:
            raise IdentityRejectedError("token failed verification") from err
        if not claims.email or not claims.user_id:
            raise IdentityRejectedError("token carries no tenant")
        return Identity(
            actor_id=_actor_id(claims.user_id),
            scope=claims.email.lower(),
            agent=claims.token_type == AGENT_TOKEN_TYPE,
        )


def build(settings: Settings) -> DcAuthIdentity:
    options = settings.auth_options
    audience = options.get("audience")
    if not audience:
        raise IdentityConfigError("APP_AUTH_AUDIENCE is required when APP_AUTH=dc-auth")
    issuer, jwks_url = options.get("issuer"), options.get("jwks_url")
    if bool(issuer) != bool(jwks_url):
        raise IdentityConfigError("set both APP_AUTH_ISSUER and APP_AUTH_JWKS_URL, or neither")
    try:
        if issuer and jwks_url:
            trusted = IssuerConfig(issuer=issuer, jwks_url=jwks_url, audience=audience)
        else:
            trusted = datacrew_issuer(audience=audience)
        return DcAuthIdentity(Verifier([trusted]))
    except IssuerConfigurationError as err:
        raise IdentityConfigError("the identity issuer settings are invalid") from err
