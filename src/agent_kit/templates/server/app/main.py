"""The app: wires the domain, the store, the identity provider and the agent the settings name.

`build_app` takes its parts as arguments so a test can hand it any of them; `create_app_from_env` is the
production factory (`uvicorn app.main:create_app_from_env --factory`).
"""

from __future__ import annotations

import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from agent_kit.http import create_agent_app, create_user_app
from agent_kit.identity import IdentityProvider, ScopeAuthorizer, ScopedPrincipal, load_identity, principal_dependency
from agent_kit.plugins import load_agent
from agent_kit.port import Agent, HmacTurnCredentials
from agent_kit.signin import BrowserSignIn, cookie_principal_dependency, load_signin
from agent_kit.tools import AppToolSurface
from agent_kit.turns import RenewableInMemoryTurnLock, TurnConfig, TurnRunner
from domain_state.ports import SystemClock
from domain_state.service import DomainService
from domain_state.stores.memory import InMemoryStore
from domain_state.stores.sqlite import SqliteStore
from domain_state.types import ActorKind, Principal
from fastapi import Depends, FastAPI
from fastapi.responses import FileResponse

from app.domain import AGENT, OWNER, SYSTEM, VIEWER, domain
from app.settings import Settings, from_environ

logger = logging.getLogger(__name__)

STATIC = Path(__file__).parent / "static"
MEMORY = ":memory:"
SYSTEM_PRINCIPAL = Principal(actor_id="app-system", actor_kind=ActorKind.system, role=SYSTEM)


def open_store(database: str) -> SqliteStore | InMemoryStore:
    """SQLite (a file path, or `:memory:`). Another store is another function here and a setting that picks it."""
    return SqliteStore(database)


def build_app(
    settings: Settings,
    *,
    identity: IdentityProvider,
    agent: Agent,
    store: SqliteStore | InMemoryStore,
    signin: BrowserSignIn | None = None,
) -> FastAPI:
    service = DomainService(
        domain, store, ScopeAuthorizer(read_only_roles=[VIEWER]), turn_lock=RenewableInMemoryTurnLock()
    )
    credentials = HmacTurnCredentials(settings.turn_key, SystemClock(), agent_id=settings.agent_id, agent_role=AGENT)
    surface = AppToolSurface(domain)
    runner = TurnRunner(
        service,
        agent=agent,
        credentials=credentials,
        tools=surface,
        system_principal=SYSTEM_PRINCIPAL,
        config=TurnConfig(transcript_collection="transcript"),
    )
    # The tools an inline agent calls run through this app, as the agent's credential; it is never served.
    surface.bind(create_agent_app(domain, service, runner))

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        yield
        await runner.aclose()
        if isinstance(store, SqliteStore):
            store.close()

    # With browser sign-in, a signed-in browser's cookie speaks for the person too; a bearer token always wins.
    if signin is None:
        resolve = principal_dependency(identity, person_role=OWNER, agent_role=AGENT, viewer_role=VIEWER)
    else:
        resolve = cookie_principal_dependency(
            identity, signin, person_role=OWNER, agent_role=AGENT, viewer_role=VIEWER
        )
    app = create_user_app(domain, service, runner, resolve, lifespan=lifespan)

    extra = identity.routes()
    if extra is not None:
        app.include_router(extra)
    if signin is not None:
        app.include_router(signin.routes(store))

    @app.get("/me", tags=["app"], summary="Who the caller is, and the scope its records belong to")
    async def me(principal: ScopedPrincipal = Depends(resolve)) -> dict[str, str]:  # noqa: B008 (a FastAPI dependency)
        return {
            "actor_id": principal.actor_id,
            "role": principal.role,
            "scope_id": principal.scope,
        }

    @app.get("/health", tags=["app"], include_in_schema=False)
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        return FileResponse(STATIC / "index.html")

    return app


def create_app_from_env() -> FastAPI:
    """Build the app from `APP_*` environment variables. A setting that is wrong stops the start with its name."""
    settings = from_environ(os.environ)
    logger.info("starting with agent plugin %s and identity provider %s", settings.agent["plugin"], settings.auth)
    return build_app(
        settings,
        identity=load_identity(settings.auth, settings.auth_options),
        agent=load_agent(settings.agent),
        store=open_store(settings.database),
        signin=load_signin(settings.signin) if settings.signin else None,
    )
