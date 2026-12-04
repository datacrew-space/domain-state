"""The `crew-auth` identity provider: crew-auth verifies the token (signature, issuer, audience, expiry, key set and
revocation); this module only maps what it verified onto an `Identity`.

Tenancy and attribution use the issuer's immutable user id and never an email address, which can be reassigned. A
token whose user id is blank, not text or email-like (after NFKC normalisation) is refused with the same 401 as any
other bad token, and so is one whose claims say the id is not immutable (`user_id_immutable`).

Configuration (deployment settings, never code):

    APP_AUTH=crew-auth    (`dc-auth`, the earlier name, selects the same provider)
    APP_AUTH_AUDIENCE=<the audience your tokens are issued for>          required
    APP_AUTH_ISSUER=<issuer>  APP_AUTH_JWKS_URL=<its key-set URL>         both, to trust an issuer you name;
                                                                          neither, for the DataCrew issuer
"""

from __future__ import annotations

import logging
from collections.abc import Mapping

from crew_auth import (
    IssuerConfig,
    IssuerConfigurationError,
    TokenInvalidError,
    TrustStoreUnavailableError,
    Verifier,
    datacrew_issuer,
)

from agent_kit.identity.port import (
    Identity,
    IdentityConfigError,
    IdentityProvider,
    IdentityRejectedError,
    IdentityUnavailableError,
    require_stable_id,
)

logger = logging.getLogger(__name__)

AGENT_TOKEN_TYPE = "credential"


class CrewAuthIdentity(IdentityProvider):
    def __init__(self, verifier: Verifier) -> None:
        self._verifier = verifier

    def authenticate(self, token: str) -> Identity:
        try:
            claims = self._verifier.verify(token)
        except TrustStoreUnavailableError as err:
            logger.warning("the issuer's keys could not be fetched (%s)", err.reason)
            raise IdentityUnavailableError("the issuer's keys could not be fetched") from err
        except TokenInvalidError as err:
            raise IdentityRejectedError("token failed verification") from err
        # Both the actor and the tenancy are the issuer's immutable user id. The email claim is never read.
        if claims.user_id_immutable is not True:
            raise IdentityRejectedError("the issuer does not vouch that the user id is immutable")
        user_id = require_stable_id(claims.user_id)
        return Identity(actor_id=user_id, scope=user_id, agent=claims.token_type == AGENT_TOKEN_TYPE)


def build(options: Mapping[str, str]) -> CrewAuthIdentity:
    audience = options.get("audience")
    if not audience:
        raise IdentityConfigError("APP_AUTH_AUDIENCE is required when APP_AUTH=crew-auth")
    issuer, jwks_url = options.get("issuer"), options.get("jwks_url")
    if bool(issuer) != bool(jwks_url):
        raise IdentityConfigError("set both APP_AUTH_ISSUER and APP_AUTH_JWKS_URL, or neither")
    try:
        if issuer and jwks_url:
            trusted = IssuerConfig(issuer=issuer, jwks_url=jwks_url, audience=audience)
        else:
            trusted = datacrew_issuer(audience=audience)
        return CrewAuthIdentity(Verifier([trusted]))
    except IssuerConfigurationError as err:
        raise IdentityConfigError("the identity issuer settings are invalid") from err
