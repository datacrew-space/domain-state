"""The error envelope over HTTP (R25) for every core error code, 404-not-403 (R23), and unexpected
exceptions left unhandled."""

from __future__ import annotations

import httpx
import pytest
from pydantic import BaseModel, Field

from domain_state.definition import Domain
from domain_state.errors import ERRORS_BY_CODE
from domain_state.model import Aggregate
from domain_state.ports import AggregateMeta, AllowAllAuthorizer
from domain_state.service import DomainService
from domain_state.types import ErrorCode, Principal
from examples import estimate_domain
from tests.conftest import ctx
from tests.fastapi.conftest import as_, client_for, make_app, op

ENVELOPE_KEYS = {"code", "message", "retryable"}


def assert_envelope(resp: httpx.Response, status: int, code: str) -> dict:
    assert resp.status_code == status, resp.text
    body = resp.json()
    assert set(body) == {"error"}
    error = body["error"]
    assert ENVELOPE_KEYS <= set(error)
    assert error["code"] == code
    return error


async def _line_item(http, estimate_id: str, **data) -> tuple[str, int]:
    resp = await http.post(f"/estimates/{estimate_id}/line_items", json=op(data={"title": "Tile", **data}))
    return resp.json()["changed"][0]["id"], resp.json()["version"]


async def test_version_conflict_is_409_with_every_touched_item(http, estimate_id):
    item_id, version = await _line_item(http, estimate_id)
    url = f"/estimates/{estimate_id}/line_items/{item_id}"
    first = await http.patch(url, json=op(base_version=version, patch={"title": "Grout"}))
    assert first.status_code == 200
    second = await http.patch(url, json=op(base_version=version, patch={"notes": "late"}), headers=as_("agent"))
    error = assert_envelope(second, 409, "version_conflict")
    assert error["retryable"] is True
    assert error["current_version"] == 3
    assert error["details"]["touched_items_changed"] is True
    (current,) = error["details"]["current_items"]
    assert current["id"] == item_id
    assert current["item"]["title"] == "Grout"
    assert error["hint"]


async def test_field_not_writable_for_a_guarded_field(http, estimate_id):
    item_id, version = await _line_item(http, estimate_id)
    resp = await http.patch(
        f"/estimates/{estimate_id}/line_items/{item_id}",
        json=op(base_version=version, patch={"approved_by": "agent-emma"}),
        headers=as_("agent"),
    )
    error = assert_envelope(resp, 403, "field_not_writable")
    assert error["field"] == "approved_by"
    assert "owner" in error["hint"]


async def test_transition_not_allowed(http, estimate_id):
    item_id, version = await _line_item(http, estimate_id)
    resp = await http.post(
        f"/estimates/{estimate_id}/line_items/{item_id}/transition",
        json=op(base_version=version, name="lock"),
        headers=as_("agent"),
    )
    assert_envelope(resp, 409, "transition_not_allowed")
    resp = await http.post(
        f"/estimates/{estimate_id}/line_items/{item_id}/transition", json=op(base_version=version, name="unlock")
    )
    assert_envelope(resp, 409, "transition_not_allowed")


async def test_unknown_transition_name_is_validation_failed(http, estimate_id):
    item_id, version = await _line_item(http, estimate_id)
    resp = await http.post(
        f"/estimates/{estimate_id}/line_items/{item_id}/transition", json=op(base_version=version, name="explode")
    )
    error = assert_envelope(resp, 422, "validation_failed")
    assert error["field"] == "name"


async def test_guard_failed_names_the_guard(rhttp, project_id):
    resp = await rhttp.post(f"/projects/{project_id}/sections", json=op(data={"title": "S", "body": "SECRET x"}))
    error = assert_envelope(resp, 422, "guard_failed")
    assert error["details"]["guard"] == "no_secrets"


async def test_ref_broken_on_deleting_a_referenced_item(rhttp, project_id):
    section = await rhttp.post(f"/projects/{project_id}/sections", json=op(data={"title": "S"}))
    section_id = section.json()["changed"][0]["id"]
    note = await rhttp.post(f"/projects/{project_id}/notes", json=op(data={"title": "N"}, parent_id=section_id))
    assert note.status_code == 201, note.text
    resp = await rhttp.request(
        "DELETE", f"/projects/{project_id}/sections/{section_id}", json=op(base_version=note.json()["version"])
    )
    error = assert_envelope(resp, 422, "ref_broken")
    assert error["item_id"] == section_id


async def test_validation_failed_from_the_core_and_from_the_request_schema(http, estimate_id):
    core = await http.post(f"/estimates/{estimate_id}/line_items", json=op(data={"quantity": -1, "title": "x"}))
    assert assert_envelope(core, 422, "validation_failed")["field"] == "quantity"
    schema = await http.post(f"/estimates/{estimate_id}/line_items", json=op(data="not an object"))
    assert assert_envelope(schema, 422, "validation_failed")["field"] == "data"
    malformed = await http.post(
        f"/estimates/{estimate_id}/line_items", content=b"{", headers={"content-type": "application/json"}
    )
    assert_envelope(malformed, 422, "validation_failed")


async def test_not_found_for_missing_aggregates_items_and_routes(http, estimate_id):
    assert_envelope(await http.get("/estimates/nope"), 404, "not_found")
    assert_envelope(await http.get("/nothing-here"), 404, "not_found")
    resp = await http.patch(f"/estimates/{estimate_id}/line_items/nope", json=op(base_version=1, patch={"title": "x"}))
    assert assert_envelope(resp, 404, "not_found")["item_id"] == "nope"
    wrong_method = await http.put(f"/estimates/{estimate_id}")
    assert_envelope(wrong_method, 405, "validation_failed")


async def test_unexpected_exceptions_are_not_swallowed(http, estimate_id):
    with pytest.raises(RuntimeError, match="host auth backend is down"):
        await http.get(f"/estimates/{estimate_id}", headers=as_("explode"))


async def test_host_http_exceptions_keep_their_own_status(http, estimate_id):
    resp = await http.get(f"/estimates/{estimate_id}", headers=as_("nobody"))
    assert resp.status_code == 401


# --- 404-not-403 for another scope's aggregate (R23) --------------------------------------------


class AcmeOnly:
    """Everyone may see scope `acme`; nobody sees anything else."""

    async def can_read(self, principal: Principal, meta: AggregateMeta) -> bool:
        return meta.scope_id == "acme"

    async def can_write(self, principal: Principal, meta: AggregateMeta) -> bool:
        return meta.scope_id == "acme"


async def test_another_scopes_aggregate_is_404_on_every_route_not_403(store, clock):
    other = await DomainService(estimate_domain.domain, store, AllowAllAuthorizer(), clock=clock).create(
        "estimate", {"title": "theirs"}, ctx(), scope_id="globex"
    )
    theirs = other.aggregate_id
    item_id = "any"  # the aggregate is refused before the item is looked up
    service = DomainService(estimate_domain.domain, store, AcmeOnly(), clock=clock)
    app = make_app(estimate_domain.domain, service)
    async with client_for(app) as http:
        refused = await http.post("/estimates", json=op(data={"title": "x"}, scope_id="globex"))
        assert_envelope(refused, 404, "not_found")
        calls = [
            ("GET", f"/estimates/{theirs}", None),
            ("GET", f"/estimates/{theirs}/outline", None),
            ("GET", f"/estimates/{theirs}/history", None),
            ("GET", f"/estimates/{theirs}/changes?since_version=0", None),
            ("GET", f"/estimates/{theirs}/views/totals", None),
            ("GET", f"/estimates/{theirs}/line_items/{item_id}", None),
            ("PATCH", f"/estimates/{theirs}", op(base_version=1, patch={"title": "mine now"})),
            ("POST", f"/estimates/{theirs}/line_items", op(data={"title": "x"})),
            ("POST", f"/estimates/{theirs}/batch", op(ops=[{"op": "create", "collection": "line_items"}])),
        ]
        for method, url, body in calls:
            resp = await http.request(method, url, json=body)
            assert_envelope(resp, 404, "not_found")
            assert theirs not in resp.json()["error"].get("hint", "")


# --- codes the example domains cannot reach yet: raised by a domain verb --------------------------

probe_domain = Domain("probe", roles=["owner"])


class Probe(Aggregate):
    title: str = "p"


probes = probe_domain.aggregate(Probe, name="probe")


class RaiseArgs(BaseModel):
    code: str = Field(description="An error code from the registry.")


@probes.verb(args=RaiseArgs)
def fail_with(draft, args: RaiseArgs) -> None:
    """Raise the named domain error, the way a verb's dependency would."""
    cls = ERRORS_BY_CODE[ErrorCode(args.code)]
    raise cls("probe failure")


# turn_in_progress has a real route (tests/fastapi/test_turns.py), so it is not probed here.
@pytest.mark.parametrize("code", sorted(c.value for c in ErrorCode if c is not ErrorCode.turn_in_progress))
async def test_every_registry_code_maps_to_its_status_on_the_envelope(store, clock, code):
    service = DomainService(probe_domain, store, AllowAllAuthorizer(), clock=clock)
    async with client_for(make_app(probe_domain, service)) as http:
        created = await http.post("/probes", json=op(data={}))
        pid = created.json()["aggregate_id"]
        resp = await http.post(f"/probes/{pid}/fail_with", json=op(base_version=1, args={"code": code}))
    cls = ERRORS_BY_CODE[ErrorCode(code)]
    error = assert_envelope(resp, cls.http_status, code)
    assert error["retryable"] is cls.retryable
    assert error["message"] == "probe failure"
