"""`GET /{type}` over HTTP: the verified caller's own aggregates, newest activity first, in pages."""

from __future__ import annotations

import httpx
import pytest

from domain_state._listing import ListSummaryWarning
from domain_state.errors import ListingNotSupportedError
from domain_state.fastapi import build_router
from domain_state.fastapi.openapi import EXTENSION
from domain_state.ports import AllowAllAuthorizer
from domain_state.service import DomainService
from domain_state.stores.memory import InMemoryStore
from tests import listing_domain
from tests.conftest import FakeClock
from tests.fastapi.conftest import as_, client_for, make_app, op
from tests.test_listing import PlainStore


@pytest.fixture
def grill_service(store, clock) -> DomainService:
    return DomainService(listing_domain.domain, store, AllowAllAuthorizer(), clock=clock)


@pytest.fixture
async def ghttp(grill_service):
    async with client_for(make_app(listing_domain.domain, grill_service)) as client:
        yield client


async def create(http: httpx.AsyncClient, who: str, kind: str, data: dict, clock: FakeClock) -> str:
    clock.advance(minutes=1)
    resp = await http.post(f"/{kind}s", json=op(data=data), headers=as_(who))
    assert resp.status_code == 201, resp.text
    return resp.json()["aggregate_id"]


async def test_the_route_returns_only_the_callers_aggregates_with_a_summary(ghttp, clock):
    mine = await create(ghttp, "owner", "session", {"title": "Mine"}, clock)
    await create(ghttp, "editor", "session", {"title": "Theirs"}, clock)
    resp = await ghttp.get("/sessions", headers=as_("owner"))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["next_cursor"] is None
    (row,) = body["items"]
    assert row["id"] == mine and row["kind"] == "session"
    assert row["summary"] == {"title": "Mine", "status": "open", "turn_count": 0}
    assert set(row) == {"id", "kind", "created_at", "updated_at", "summary"}
    theirs = (await ghttp.get("/sessions", headers=as_("editor"))).json()["items"]
    assert [r["summary"]["title"] for r in theirs] == ["Theirs"]


async def test_pages_with_a_cursor_and_a_borrowed_cursor_is_a_422_not_someone_elses_rows(ghttp, clock):
    for i in range(3):
        await create(ghttp, "owner", "session", {"title": f"o{i}"}, clock)
    await create(ghttp, "editor", "session", {"title": "e0"}, clock)
    first = (await ghttp.get("/sessions", params={"limit": 2}, headers=as_("owner"))).json()
    assert [r["summary"]["title"] for r in first["items"]] == ["o2", "o1"]
    second = (
        await ghttp.get("/sessions", params={"limit": 2, "cursor": first["next_cursor"]}, headers=as_("owner"))
    ).json()
    assert [r["summary"]["title"] for r in second["items"]] == ["o0"]
    assert second["next_cursor"] is None
    stolen = await ghttp.get("/sessions", params={"cursor": first["next_cursor"]}, headers=as_("editor"))
    assert stolen.status_code == 422
    assert stolen.json()["error"]["code"] == "validation_failed"
    assert stolen.json()["error"]["field"] == "cursor"
    assert "o0" not in stolen.text


async def test_a_bad_limit_is_a_validation_error_and_a_huge_one_is_capped(ghttp, clock):
    await create(ghttp, "owner", "session", {"title": "a"}, clock)
    assert (await ghttp.get("/sessions", params={"limit": 0}, headers=as_("owner"))).status_code == 422
    assert (await ghttp.get("/sessions", params={"limit": 100000}, headers=as_("owner"))).status_code == 200


async def test_a_kind_not_declared_listable_has_no_list_route(ghttp, clock):
    await create(ghttp, "owner", "draft", {"text": "private"}, clock)
    resp = await ghttp.get("/drafts", headers=as_("owner"))
    assert resp.status_code in (404, 405)
    assert "private" not in resp.text


async def test_the_route_is_described_in_the_openapi_document(grill_service):
    schema = make_app(listing_domain.domain, grill_service).openapi()
    operation = schema["paths"]["/sessions"]["get"]
    assert operation["operationId"] == "grill_list_session"
    assert operation[EXTENSION] == {"aggregate": "session", "op": "list"}
    assert "get" not in schema["paths"].get("/drafts", {})
    row = schema["components"]["schemas"]["SessionListRow"]
    assert {"$ref": "#/components/schemas/SessionRow"} in row["properties"]["summary"]["anyOf"]


async def test_building_the_router_over_a_store_without_listing_fails_early(clock):
    service = DomainService(listing_domain.domain, PlainStore(InMemoryStore()), AllowAllAuthorizer(), clock=clock)
    with pytest.raises(ListingNotSupportedError):
        build_router(listing_domain.domain, service, lambda: None)


async def test_a_row_whose_summary_cannot_be_built_comes_back_with_a_null_summary_not_a_500(ghttp, clock):
    await create(ghttp, "owner", "report", {"body": "fine"}, clock)
    await create(ghttp, "owner", "report", {"body": "x" * 3000}, clock)
    with pytest.warns(ListSummaryWarning, match="left out"):
        resp = await ghttp.get("/reports", headers=as_("owner"))
    assert resp.status_code == 200, resp.text
    assert [r["summary"] for r in resp.json()["items"]] == [None, {"body": "fine"}]
