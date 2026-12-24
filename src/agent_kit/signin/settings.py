"""Sign-in settings, read from the environment (deployment settings, never code).

    APP_SIGNIN=datacrew                 the provider (an entry point of the group `agent_kit.signin`); unset: no browser
                                        sign-in, only bearer tokens identify a caller
    APP_SIGNIN_COOKIE_KEY               signs the session cookie: 32 characters or more, the same on every replica
    APP_SIGNIN_COOKIE_KEY_PREVIOUS      the key being retired: its cookies are still accepted
    APP_SIGNIN_ISSUER / _JWKS_URL / _SSO_URL / _AUDIENCE / _RESOURCE / _SESSION_SECONDS    the provider's own

`APP_SIGNIN_RESOURCE` names this app to the issuer. It has no default here: the app passes its own as `resource`.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

from pydantic import SecretStr

from agent_kit.signin.cookies import MIN_COOKIE_KEY_LENGTH
from agent_kit.signin.port import SignInConfigError

PROVIDER_VARIABLE = "APP_SIGNIN"
KEY_VARIABLE = "APP_SIGNIN_COOKIE_KEY"
PREVIOUS_KEY_VARIABLE = "APP_SIGNIN_COOKIE_KEY_PREVIOUS"
OPTION_VARIABLES = (
    ("issuer", "APP_SIGNIN_ISSUER"),
    ("jwks_url", "APP_SIGNIN_JWKS_URL"),
    ("sso_url", "APP_SIGNIN_SSO_URL"),
    ("audience", "APP_SIGNIN_AUDIENCE"),
    ("resource", "APP_SIGNIN_RESOURCE"),
    ("session_seconds", "APP_SIGNIN_SESSION_SECONDS"),
)


@dataclass(frozen=True)
class SignInSettings:
    name: str
    """The provider's name (an entry point of the group `agent_kit.signin`)."""
    options: Mapping[str, str] = field(default_factory=dict)
    """`issuer`, `jwks_url`, `sso_url`, `audience`, `resource`, `session_seconds`, for providers that take them."""
    key: SecretStr | None = None
    """Signs the session cookie. At least `MIN_COOKIE_KEY_LENGTH` characters; the same on every replica."""
    key_previous: SecretStr | None = None
    """The key being retired: cookies it signed are still accepted, new ones use `key`."""


def from_environ(environ: Mapping[str, str], *, resource: str | None = None) -> SignInSettings | None:
    """The sign-in settings in `environ`, or None when `APP_SIGNIN` is unset. `resource` is the app's own name for
    the issuer, used unless `APP_SIGNIN_RESOURCE` says otherwise. Raises `SignInConfigError` naming what is wrong."""
    name = environ.get(PROVIDER_VARIABLE)
    if not name:
        return None
    keys: dict[str, SecretStr | None] = {}
    wrong = []
    for variable in (KEY_VARIABLE, PREVIOUS_KEY_VARIABLE):
        value = environ.get(variable)
        if value and len(value) < MIN_COOKIE_KEY_LENGTH:
            wrong.append(f"{variable} must be at least {MIN_COOKIE_KEY_LENGTH} characters")
        keys[variable] = SecretStr(value) if value else None
    options = {key: environ[variable] for key, variable in OPTION_VARIABLES if environ.get(variable)}
    if "resource" not in options:
        if not resource:
            wrong.append("APP_SIGNIN_RESOURCE is required (this app's name to the issuer; the app gives no default)")
        else:
            options["resource"] = resource
    if wrong:
        raise SignInConfigError(*wrong)
    return SignInSettings(name=name, options=options, key=keys[KEY_VARIABLE], key_previous=keys[PREVIOUS_KEY_VARIABLE])


def stray_settings(environ: Mapping[str, str]) -> list[str]:
    """One line for each `APP_SIGNIN_*` setting that is set while `APP_SIGNIN` is not."""
    if environ.get(PROVIDER_VARIABLE):
        return []
    return [
        f"{variable} is set but APP_SIGNIN is not (name a sign-in provider, or remove {variable})"
        for variable in sorted(environ)
        if variable.startswith(f"{PROVIDER_VARIABLE}_") and environ[variable]
    ]
