"""Ready-made apps over one `DomainService` (contract section 6, "Two apps").

The agent app takes turn credentials and nothing else: it is what a tool call and a remote agent reach. The user
app takes the host's own authentication and also carries the turn routes. Both serve the same state routes from
the same service, so a write is the same write however it arrives.
"""

from typing import Any

from fastapi import FastAPI

from agent_kit.http.auth import credential_principal_dependency, install_credential_handler
from agent_kit.turns import TurnRunner
from domain_state.definition import Domain
from domain_state.fastapi.errors import install_error_handlers
from domain_state.fastapi.openapi import domain_openapi
from domain_state.fastapi.router import build_router
from domain_state.service import DomainService


def create_agent_app(domain: Domain, service: DomainService, runner: TurnRunner, **fastapi_kwargs: Any) -> FastAPI:
    """The domain's state routes, behind the turn credential (`TurnRunner.authenticate`)."""
    fastapi_kwargs.setdefault("title", f"{domain.name} (agent)")
    app = FastAPI(**fastapi_kwargs)
    app.include_router(build_router(domain, service, credential_principal_dependency(runner)))
    install_error_handlers(app)
    install_credential_handler(app)
    domain_openapi(app, domain)
    return app
