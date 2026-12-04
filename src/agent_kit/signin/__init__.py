"""DataCrew browser sign-in as an importable module (issue #94), built on crew-auth and `agent_kit.identity`.

An app imports this instead of carrying its own copy: the sign-in port (`BrowserSignIn`), the provider agent_kit
ships (`datacrew`, in `agent_kit.signin.datacrew`), the request dependency that accepts a bearer token or the sign-in
cookie (`cookie_principal_dependency`), the settings (`from_environ`, `problems`) and discovery (`load_signin`, the
entry-point group `agent_kit.signin`). The issuer's key set is crew-auth's; the single-use handoff record goes through
the domain-state store, so it holds on every store.
"""

from agent_kit.signin.cookies import (
    CookieInvalidError,
    CookieSigner,
    QueryRedactingFilter,
    SignedCookie,
    hide_query_values_in_access_log,
    origin_allows,
    safe_next,
)
from agent_kit.signin.keys import CrewAuthKeys, KeySetUnavailableError, UnknownKeyError
from agent_kit.signin.port import BrowserSignIn, SignInConfigError
from agent_kit.signin.principal import cookie_principal_dependency
from agent_kit.signin.registry import ENTRY_POINT_GROUP, available_signins, load_signin, problems
from agent_kit.signin.settings import SignInSettings, from_environ

__all__ = [
    "ENTRY_POINT_GROUP",
    "BrowserSignIn",
    "CookieInvalidError",
    "CookieSigner",
    "CrewAuthKeys",
    "KeySetUnavailableError",
    "QueryRedactingFilter",
    "SignInConfigError",
    "SignInSettings",
    "SignedCookie",
    "UnknownKeyError",
    "available_signins",
    "cookie_principal_dependency",
    "from_environ",
    "hide_query_values_in_access_log",
    "load_signin",
    "origin_allows",
    "problems",
    "safe_next",
]
