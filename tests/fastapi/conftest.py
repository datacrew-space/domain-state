"""HTTP fixtures: a real FastAPI app per domain over InMemoryStore, driven through httpx's ASGITransport.

The principal dependency stands in for the host's auth: it maps an `X-Principal` header to one of the
test principals, the way a real host maps a token to a stable principal id.
"""

from __future__ import annotations

import uuid
from typing import Annotated

import httpx
import pytest
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from domain_state.fastapi import build_router, domain_openapi, install_error_handlers
from domain_state.ports import AllowAllAuthorizer
from domain_state.service import DomainService
from domain_state.types import Principal
from examples import estimate_domain
from tests import research_domain
from tests.conftest import AGENT, EDITOR, OWNER, VIEWER

PRINCIPALS = {"owner": OWNER, "editor": EDITOR, "agent": AGENT, "viewer": VIEWER}


async def principal_from_header(x_principal: str = Header("owner")) -> Principal:
    if x_principal == "explode":
        raise RuntimeError("host auth backend is down")
    try:
        return PRINCIPALS[x_principal]
    except KeyError:
        raise HTTPException(status_code=401, detail="unknown principal") from None


async def principal_from_bearer(
    credentials: Annotated[HTTPAuthorizationCredentials, Depends(HTTPBearer())],
) -> Principal:
    """A host dependency declared through a security scheme, so the OpenAPI document states how to auth."""
    return PRINCIPALS.get(credentials.credentials, OWNER)


def make_app(domain, service: DomainService) -> FastAPI:
    app = FastAPI()
    app.include_router(build_router(domain, service, principal_from_header))
    install_error_handlers(app)
    domain_openapi(app, domain)
    return app


def client_for(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


def op(**kwargs) -> dict:
    """A mutation body with a fresh op_id (like a tool-call id)."""
    return {"op_id": uuid.uuid4().hex, **kwargs}


def as_(who: str) -> dict[str, str]:
    return {"X-Principal": who}


@pytest.fixture
def estimate_service(store, clock) -> DomainService:
    return DomainService(estimate_domain.domain, store, AllowAllAuthorizer(), clock=clock)


@pytest.fixture
def research_service(store, clock) -> DomainService:
    return DomainService(research_domain.domain, store, AllowAllAuthorizer(), clock=clock)


@pytest.fixture
def estimate_app(estimate_service) -> FastAPI:
    return make_app(estimate_domain.domain, estimate_service)


@pytest.fixture
def research_app(research_service) -> FastAPI:
    return make_app(research_domain.domain, research_service)


@pytest.fixture
async def http(estimate_app):
    async with client_for(estimate_app) as client:
        yield client


@pytest.fixture
async def rhttp(research_app):
    async with client_for(research_app) as client:
        yield client


@pytest.fixture
async def estimate_id(http) -> str:
    resp = await http.post("/estimates", json=op(data={"title": "Kitchen"}))
    assert resp.status_code == 201, resp.text
    return resp.json()["aggregate_id"]


@pytest.fixture
async def project_id(rhttp) -> str:
    resp = await rhttp.post("/projects", json=op(data={"title": "Hunt"}))
    assert resp.status_code == 201, resp.text
    return resp.json()["aggregate_id"]
