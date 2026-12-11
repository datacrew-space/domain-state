"""Ready-made apps over one `DomainService` (contract section 6, "Two apps").

The agent app takes turn credentials and nothing else: it is what a tool call and a remote agent reach. The user
app takes the host's own authentication and also carries the turn routes. Both serve the same state routes from
the same service, so a write is the same write however it arrives.
"""

from collections.abc import Callable
from typing import Any

from fastapi import FastAPI

from agent_kit.http.auth import (
    credential_principal_dependency,
    install_credential_handler,
    install_delegation_handler,
    install_unparsable_body_handler,
)
from agent_kit.http.router import build_agent_router
from agent_kit.port import DelegationSessions
from agent_kit.turns import TurnRunner
from domain_state.definition import Domain
from domain_state.fastapi.errors import install_error_handlers
from domain_state.fastapi.openapi import check_unique, domain_openapi
from domain_state.fastapi.router import build_router
from domain_state.service import DomainService


def create_agent_app(domain: Domain, service: DomainService, runner: TurnRunner, **fastapi_kwargs: Any) -> FastAPI:
    """The domain's state routes, behind the turn credential (`TurnRunner.authenticate`). Serves no `/docs`, `/redoc`
    or `/openapi.json` unless the caller passes those URLs."""
    fastapi_kwargs.setdefault("title", f"{domain.name} (agent)")
    # No documentation pages: nothing is served without a credential. The schema is read in process (`openapi()`).
    for off in ("docs_url", "redoc_url", "openapi_url", "swagger_ui_oauth2_redirect_url"):
        fastapi_kwargs.setdefault(off, None)
    app = FastAPI(**fastapi_kwargs)
    app.include_router(build_router(domain, service, credential_principal_dependency(runner)))
    install_error_handlers(app)
    install_credential_handler(app)
    install_unparsable_body_handler(app, runner)
    domain_openapi(app, domain)
    return app


def create_user_app(
    domain: Domain,
    service: DomainService,
    runner: TurnRunner,
    principal_dependency: Callable[..., Any],
    *,
    keepalive: float = 15.0,
    poll_interval: float = 1.0,
    delegations: DelegationSessions | None = None,
    **fastapi_kwargs: Any,
) -> FastAPI:
    """The domain's state routes and the turn routes, behind the host's own authentication.

    `delegations` (the app's `SessionDelegations`) makes every turn carry its caller's delegated token; see
    `build_agent_router`.

    `principal_dependency` turns the host's credential into a `Principal`, as for `build_router`. The tool surface
    is not bound here: a tool call is the agent's, so it runs through `create_agent_app` (contract section 6)."""
    fastapi_kwargs.setdefault("title", domain.name)
    app = FastAPI(**fastapi_kwargs)
    state = build_router(domain, service, principal_dependency)
    turns = build_agent_router(
        domain, runner, principal_dependency, keepalive=keepalive, poll_interval=poll_interval, delegations=delegations
    )
    check_unique(
        route.operation_id for router in (state, turns) for route in router.routes if hasattr(route, "operation_id")
    )
    app.include_router(state)
    app.include_router(turns)
    install_error_handlers(app)
    install_delegation_handler(app)
    domain_openapi(app, domain)
    return app
