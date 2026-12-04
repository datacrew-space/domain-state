"""App identity as an importable module, built on crew-auth (issue #89).

An app imports this instead of carrying its own copy: the port (`IdentityProvider`, `Identity`), the two providers
agent_kit ships (`local` for development, `crew-auth` for DataCrew sign-in and any issuer you name), the request
dependency (`principal_dependency`) and the authorizer that keeps tenants apart (`ScopeAuthorizer`). Token
verification and key sets are crew-auth's; nothing here verifies a token itself.

A person's session can also hold a delegated token (`SessionDelegations`), which each turn hands to its provider and
which the app's API accepts as that person (`accepting_delegated_tokens`): see `agent_kit.identity.delegated`.
"""

from agent_kit.identity.delegated import (
    DelegatedSession,
    DelegatedTokenIdentity,
    SessionDelegations,
    accepting_delegated_tokens,
)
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
    "DelegatedSession",
    "DelegatedTokenIdentity",
    "Identity",
    "IdentityConfigError",
    "IdentityProvider",
    "IdentityRejectedError",
    "IdentityUnavailableError",
    "LocalIdentity",
    "LocalIssuer",
    "ScopeAuthorizer",
    "ScopedPrincipal",
    "SessionDelegations",
    "accepting_delegated_tokens",
    "available_providers",
    "load_identity",
    "principal_dependency",
    "require_stable_id",
]
