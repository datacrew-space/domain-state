"""HTTP layer for agent turns (needs the `agent-kit` extra): the credential dependency, apps and turn routes."""

from agent_kit.http.app import create_agent_app
from agent_kit.http.auth import (
    REFUSED_BODY,
    CredentialRefused,
    credential_principal_dependency,
    install_credential_handler,
)

__all__ = [
    "REFUSED_BODY",
    "CredentialRefused",
    "create_agent_app",
    "credential_principal_dependency",
    "install_credential_handler",
]
