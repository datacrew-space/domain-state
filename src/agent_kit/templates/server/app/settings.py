"""Deployment settings, read once from the environment. Every name starts with `APP_`.

Choosing the agent and the identity provider is configuration here and nothing else: no code changes when a
deployment picks another. Secrets (the endpoint's key, the turn key) are read from the environment only.
"""

from __future__ import annotations

import json
import logging
import secrets
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from agent_kit.signin import SignInConfigError, SignInSettings
from agent_kit.signin import from_environ as signin_from_environ
from pydantic import SecretStr

from app.domain import DOMAIN_NAME

logger = logging.getLogger(__name__)

DEFAULT_DATABASE = "app.db"
DEFAULT_AGENT_PLUGIN = "openai_compatible"
DEFAULT_ENDPOINT = {"base_url": "http://127.0.0.1:11434/v1", "model": "local-model"}
"""What the default plugin uses until the deployment says otherwise: a model server on this machine."""
MIN_TURN_KEY_LENGTH = 32


class SettingsError(ValueError):
    """A setting is wrong. The message names the variable and never repeats its value."""


@dataclass(frozen=True)
class Settings:
    database: str = DEFAULT_DATABASE
    """A SQLite file path, or `:memory:`."""
    agent: Mapping[str, Any] = field(default_factory=lambda: {"plugin": DEFAULT_AGENT_PLUGIN, **DEFAULT_ENDPOINT})
    """What `agent_kit.plugins.load_agent` takes: `plugin` names the plugin, the rest is its own settings."""
    auth: str = ""
    """The identity provider's name (an entry point of the group `agent_kit.identity`). There is no default: an empty
    name stops the start, so the local development issuer is never active by accident."""
    auth_options: Mapping[str, str] = field(default_factory=dict)
    """`audience`, `issuer` and `jwks_url`, for providers that take them."""
    turn_key: SecretStr = field(default_factory=lambda: SecretStr(secrets.token_urlsafe(48)))
    agent_id: str = "app-agent"
    """The `actor_id` the agent's writes are attributed to."""
    signin: SignInSettings | None = None
    """Browser sign-in (`APP_SIGNIN`, an entry point of the group `agent_kit.signin`), or None: then only bearer tokens
    identify a caller. The sign-in code is domain-state's `agent_kit.signin`; this app only passes settings."""


def _json_object(name: str, raw: str) -> dict[str, Any]:
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as err:
        raise SettingsError(f"{name} must be a JSON object (invalid JSON at position {err.pos})") from None
    if not isinstance(value, dict):
        raise SettingsError(f"{name} must be a JSON object")
    return value


def from_environ(environ: Mapping[str, str]) -> Settings:
    """Settings from `environ` (normally `os.environ`). Anything unset takes its default, except `APP_AUTH`, which
    must be set."""
    auth = environ.get("APP_AUTH")
    if not auth:
        raise SettingsError(
            "APP_AUTH is not set: choose an identity provider. APP_AUTH=local is a development issuer that signs in "
            "anyone on this machine and must not face other users; a deployment sets a provider that verifies a real "
            "issuer (see the README, Identity)"
        )

    plugin = environ.get("APP_AGENT_PLUGIN") or DEFAULT_AGENT_PLUGIN
    extra = (
        _json_object("APP_AGENT_SETTINGS", environ["APP_AGENT_SETTINGS"]) if environ.get("APP_AGENT_SETTINGS") else {}
    )
    if "plugin" in extra:
        raise SettingsError("APP_AGENT_SETTINGS must not hold 'plugin'; use APP_AGENT_PLUGIN")
    agent: dict[str, Any] = {"plugin": plugin}
    if plugin == DEFAULT_AGENT_PLUGIN:
        agent.update(DEFAULT_ENDPOINT)
    agent.update(extra)
    if environ.get("APP_AGENT_API_KEY"):
        agent["api_key"] = environ["APP_AGENT_API_KEY"]

    options = {
        key: environ[var]
        for key, var in (
            ("audience", "APP_AUTH_AUDIENCE"),
            ("issuer", "APP_AUTH_ISSUER"),
            ("jwks_url", "APP_AUTH_JWKS_URL"),
        )
        if environ.get(var)
    }

    turn_key = environ.get("APP_TURN_KEY")
    if turn_key and len(turn_key) < MIN_TURN_KEY_LENGTH:
        raise SettingsError(f"APP_TURN_KEY must be at least {MIN_TURN_KEY_LENGTH} characters")
    if not turn_key:
        logger.info("APP_TURN_KEY is not set: turn credentials are signed with a key made for this process")
    try:
        signin = signin_from_environ(environ, resource=DOMAIN_NAME)
    except SignInConfigError as err:
        raise SettingsError(str(err)) from None
    if signin is not None and signin.key is not None and signin.key.get_secret_value() == turn_key:
        raise SettingsError("APP_SIGNIN_COOKIE_KEY must differ from APP_TURN_KEY")
    return Settings(
        database=environ.get("APP_DATABASE") or DEFAULT_DATABASE,
        agent=agent,
        auth=auth,
        auth_options=options,
        turn_key=SecretStr(turn_key) if turn_key else SecretStr(secrets.token_urlsafe(48)),
        signin=signin,
    )
