"""Provider discovery: a provider is an entry point in the group `agent_kit.identity` that builds an
`IdentityProvider` from the app's auth options, and `APP_AUTH` picks one by name. agent_kit registers `local` and
`crew-auth`; an app that needs another registers its own in the same group."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from importlib.metadata import EntryPoint, entry_points

from agent_kit.identity.port import IdentityConfigError, IdentityProvider

ENTRY_POINT_GROUP = "agent_kit.identity"
NO_PROVIDER_MESSAGE = (
    "APP_AUTH is not set: choose an identity provider. `local` is a development issuer that signs in anyone on this "
    "machine and must not face other users; a deployment sets APP_AUTH to a provider that verifies a real issuer "
    "(see the README, Identity)"
)

ProviderBuilder = Callable[[Mapping[str, str]], IdentityProvider]


def available_providers() -> dict[str, EntryPoint]:
    return {entry.name: entry for entry in entry_points(group=ENTRY_POINT_GROUP)}


def load_identity(name: str, options: Mapping[str, str] | None = None) -> IdentityProvider:
    """Build the provider `name` (the app's `APP_AUTH`) from `options` (`audience`, `issuer`, `jwks_url`). An empty
    or unknown name, or a provider whose package is not installed, is an `IdentityConfigError` that says what to do."""
    providers = available_providers()
    if not name:
        raise IdentityConfigError(NO_PROVIDER_MESSAGE)
    if name not in providers:
        raise IdentityConfigError(f"no identity provider named {name!r}; installed: {sorted(providers)}")
    try:
        build: ProviderBuilder = providers[name].load()
    except ImportError as err:
        raise IdentityConfigError(
            f"the identity provider {name!r} needs a package that is not installed ({err.name}); "
            f"install it, or set APP_AUTH to one of {sorted(providers)}"
        ) from err
    return build(options or {})
