"""App identity as an importable module, built on crew-auth (issue #89).

An app imports this instead of carrying its own copy: the port (`IdentityProvider`, `Identity`), the two providers
agent_kit ships (`local` for development, `crew-auth` for DataCrew sign-in and any issuer you name), the request
dependency (`principal_dependency`) and the authorizer that keeps tenants apart (`ScopeAuthorizer`). Token
verification and key sets are crew-auth's; nothing here verifies a token itself.
"""

from agent_kit.identity.local import LocalIdentity, LocalIssuer
from agent_kit.identity.port import (
    Identity,
    IdentityConfigError,
    IdentityProvider,
    IdentityRejectedError,
    IdentityUnavailableError,
    require_stable_id,
)
from agent_kit.identity.principal import ScopeAuthorizer, ScopedPrincipal, principal_dependency
from agent_kit.identity.registry import ENTRY_POINT_GROUP, available_providers, load_identity

__all__ = [
    "ENTRY_POINT_GROUP",
    "Identity",
    "IdentityConfigError",
    "IdentityProvider",
    "IdentityRejectedError",
    "IdentityUnavailableError",
    "LocalIdentity",
    "LocalIssuer",
    "ScopeAuthorizer",
    "ScopedPrincipal",
    "available_providers",
    "load_identity",
    "principal_dependency",
    "require_stable_id",
]
