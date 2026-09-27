"""`create_app(domain, service, principal_dependency)`: a ready FastAPI app for one domain.

The same three steps every host would otherwise repeat: include the generated router, install the error
envelope handlers, and wrap `app.openapi` so it carries `info.x-domain-state` and refuses duplicate operation
ids (checked now, so a clash fails at startup). Hosts that already have an app call those three themselves.
"""

from collections.abc import Callable
from typing import Any

from fastapi import FastAPI

from domain_state.definition import Domain
from domain_state.fastapi.errors import install_error_handlers
from domain_state.fastapi.openapi import domain_openapi
from domain_state.fastapi.router import build_router
from domain_state.service import DomainService


def create_app(
    domain: Domain,
    service: DomainService,
    principal_dependency: Callable[..., Any],
    *,
    turn_routes: bool = False,
    scope_dependency: Callable[..., Any] | None = None,
    **fastapi_kwargs: Any,
) -> FastAPI:
    """Build a FastAPI app serving `domain` through `service`.

    `principal_dependency` is the host's credential-to-`Principal` dependency; declare it with a
    `fastapi.security` scheme (for example `HTTPBearer`) so the OpenAPI document states how callers
    authenticate. `turn_routes` and `scope_dependency` are passed to `build_router`. Any other keyword goes to `FastAPI(...)`; the title defaults to the domain name.
    """
    fastapi_kwargs.setdefault("title", domain.name)
    app = FastAPI(**fastapi_kwargs)
    app.include_router(
        build_router(domain, service, principal_dependency, turn_routes=turn_routes, scope_dependency=scope_dependency)
    )
    install_error_handlers(app)
    domain_openapi(app, domain)
    return app
