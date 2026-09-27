"""Where a created aggregate's scope comes from: the body by default, or a host `scope_dependency` (a
path segment, a header, the credential) that then replaces the body field."""

from __future__ import annotations

from fastapi import FastAPI, Header

from domain_state.fastapi import build_router, create_app, domain_openapi, install_error_handlers
from domain_state.ports import AggregateMeta
from domain_state.service import DomainService
from domain_state.types import Principal
from examples import estimate_domain
from tests.fastapi.conftest import client_for, op, principal_from_header
from tests.fastapi.test_errors import assert_envelope


class AcmeOnly:
    async def can_read(self, principal: Principal, meta: AggregateMeta) -> bool:
        return meta.scope_id == "acme"

    async def can_write(self, principal: Principal, meta: AggregateMeta) -> bool:
        return meta.scope_id == "acme"


async def scope_from_header(x_scope: str = Header()) -> str:
    return x_scope


async def test_scope_from_a_header_dependency(store, clock):
    service = DomainService(estimate_domain.domain, store, AcmeOnly(), clock=clock)
    app = create_app(estimate_domain.domain, service, principal_from_header, scope_dependency=scope_from_header)
    async with client_for(app) as http:
        created = await http.post("/estimates", json=op(data={"title": "K"}), headers={"X-Scope": "acme"})
        assert created.status_code == 201, created.text
        stored = await store.load(created.json()["aggregate_id"])
        assert stored.scope_id == "acme"
        refused = await http.post("/estimates", json=op(data={"title": "K"}), headers={"X-Scope": "globex"})
        assert_envelope(refused, 404, "not_found")
        # The body can no longer name a scope: the dependency is the only source.
        smuggled = await http.post(
            "/estimates", json=op(data={"title": "K"}, scope_id="acme"), headers={"X-Scope": "globex"}
        )
        assert_envelope(smuggled, 422, "validation_failed")
    create_body = app.openapi()["components"]["schemas"]["EstimatingCreateEstimateRequest"]
    assert "scope_id" not in create_body["properties"]


async def test_scope_from_a_path_prefix(store, clock):
    async def scope_from_path(scope_id: str) -> str:
        return scope_id

    service = DomainService(estimate_domain.domain, store, AcmeOnly(), clock=clock)
    app = FastAPI()
    app.include_router(
        build_router(estimate_domain.domain, service, principal_from_header, scope_dependency=scope_from_path),
        prefix="/scopes/{scope_id}",
    )
    install_error_handlers(app)
    domain_openapi(app, estimate_domain.domain)
    async with client_for(app) as http:
        created = await http.post("/scopes/acme/estimates", json=op(data={"title": "K"}))
        assert created.status_code == 201, created.text
        assert (await store.load(created.json()["aggregate_id"])).scope_id == "acme"
        assert_envelope(await http.post("/scopes/globex/estimates", json=op(data={"title": "K"})), 404, "not_found")
