"""HTTP layer for agent turns (needs the `agent-kit` extra): the credential dependency, apps and turn routes."""

from agent_kit.http.app import create_agent_app, create_user_app
from agent_kit.http.auth import (
    REFUSED_BODY,
    CredentialRefused,
    credential_principal_dependency,
    install_credential_handler,
    install_delegation_handler,
)
from agent_kit.http.router import StartTurnRequest, TurnStartedResponse, build_agent_router

__all__ = [
    "REFUSED_BODY",
    "CredentialRefused",
    "StartTurnRequest",
    "TurnStartedResponse",
    "build_agent_router",
    "create_agent_app",
    "create_user_app",
    "credential_principal_dependency",
    "install_credential_handler",
    "install_delegation_handler",
]
