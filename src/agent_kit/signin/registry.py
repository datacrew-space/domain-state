"""Provider discovery: a provider is an entry point in the group `agent_kit.signin` that builds a `BrowserSignIn` from
the app's `SignInSettings`, and `APP_SIGNIN` picks one by name. agent_kit registers `datacrew`; an app that needs
another registers its own in the same group.

`problems` is the deploy gate: every setting that is missing or wrong, by name, never by value."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from importlib.metadata import EntryPoint, entry_points

from agent_kit.signin.port import BrowserSignIn, SignInConfigError
from agent_kit.signin.settings import KEY_VARIABLE, SignInSettings, from_environ, stray_settings

ENTRY_POINT_GROUP = "agent_kit.signin"

ProviderBuilder = Callable[[SignInSettings], BrowserSignIn]


def available_signins() -> dict[str, EntryPoint]:
    return {entry.name: entry for entry in entry_points(group=ENTRY_POINT_GROUP)}


def load_signin(settings: SignInSettings) -> BrowserSignIn:
    """The provider `settings.name` (the app's `APP_SIGNIN`), built from `settings`. An unknown name, or a provider
    whose package is not installed, is a `SignInConfigError` that says what to do."""
    providers = available_signins()
    if settings.name not in providers:
        raise SignInConfigError(f"no sign-in provider named {settings.name!r}; installed: {sorted(providers)}")
    try:
        build: ProviderBuilder = providers[settings.name].load()
    except ImportError as err:
        raise SignInConfigError(
            f"the sign-in provider {settings.name!r} needs a package that is not installed ({err.name})"
        ) from err
    return build(settings)


def problems(
    environ: Mapping[str, str],
    *,
    resource: str | None = None,
    distinct_from: Mapping[str, str] | None = None,
) -> list[str]:
    """What is wrong with the sign-in settings in `environ` for a real deployment, one line each. Sign-in is optional:
    none set is no problem. `distinct_from` maps the name of another secret the app holds (such as its turn key) to its
    value: the cookie key may not equal any of them."""
    stray = stray_settings(environ)
    if stray:
        return stray
    try:
        settings = from_environ(environ, resource=resource)
        if settings is None:
            return []
        found = [
            f"{KEY_VARIABLE} must differ from {name}"
            for name, value in (distinct_from or {}).items()
            if settings.key is not None and value and settings.key.get_secret_value() == value
        ]
        return [*found, *load_signin(settings).production_problems()]
    except SignInConfigError as err:
        return list(err.problems)
