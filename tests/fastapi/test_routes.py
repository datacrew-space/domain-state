"""The generated route table (design "Generated HTTP surface"), its OpenAPI metadata (R33, R24) and every
mutation route exercised over HTTP for both example domains."""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from pydantic import Field

from domain_state.definition import Domain
from domain_state.fastapi import build_router, domain_openapi
from domain_state.model import Aggregate, Item
from domain_state.ports import AllowAllAuthorizer
from domain_state.service import DomainService
from domain_state.stores.memory import InMemoryStore
from examples import estimate_domain
from tests import research_domain
from tests.fastapi.conftest import as_, make_app, op, principal_from_header

ESTIMATE_ROUTES = {
    ("POST", "/estimates", "estimating_create_estimate"),
    ("GET", "/estimates/{aggregate_id}", "estimating_get_estimate"),
    ("PATCH", "/estimates/{aggregate_id}", "estimating_update_estimate"),
    ("GET", "/estimates/{aggregate_id}/outline", "estimating_outline_estimate"),
    ("GET", "/estimates/{aggregate_id}/history", "estimating_history_estimate"),
    ("GET", "/estimates/{aggregate_id}/changes", "estimating_changes_estimate"),
    ("GET", "/estimates/{aggregate_id}/views/totals", "estimating_view_totals_estimate"),
    ("POST", "/estimates/{aggregate_id}/batch", "estimating_batch_estimate"),
    ("POST", "/estimates/{aggregate_id}/line_items", "estimating_create_line_items"),
    ("GET", "/estimates/{aggregate_id}/line_items/{item_id}", "estimating_get_line_items"),
    ("PATCH", "/estimates/{aggregate_id}/line_items/{item_id}", "estimating_update_line_items"),
    ("DELETE", "/estimates/{aggregate_id}/line_items/{item_id}", "estimating_delete_line_items"),
    ("PUT", "/estimates/{aggregate_id}/line_items/{item_id}/verdict", "estimating_set_verdict_line_items"),
    ("POST", "/estimates/{aggregate_id}/line_items/{item_id}/move", "estimating_move_line_items"),
    ("POST", "/estimates/{aggregate_id}/line_items/{item_id}/transition", "estimating_transition_line_items"),
    ("POST", "/estimates/{aggregate_id}/line_items/{item_id}/mark_not_needed", "estimating_mark_not_needed_line_items"),
    ("POST", "/estimates/{aggregate_id}/line_items/{item_id}/restore", "estimating_restore_line_items"),
    ("POST", "/estimates/{aggregate_id}/line_items/{item_id}/approve", "estimating_approve_line_items"),
}

RESEARCH_ROUTES = {
    ("POST", "/projects", "research_create_project"),
    ("GET", "/projects/{aggregate_id}", "research_get_project"),
    ("PATCH", "/projects/{aggregate_id}", "research_update_project"),
    ("GET", "/projects/{aggregate_id}/outline", "research_outline_project"),
    ("GET", "/projects/{aggregate_id}/history", "research_history_project"),
    ("GET", "/projects/{aggregate_id}/changes", "research_changes_project"),
    ("GET", "/projects/{aggregate_id}/views/progress", "research_view_progress_project"),
    ("POST", "/projects/{aggregate_id}/transition", "research_transition_project"),
    ("POST", "/projects/{aggregate_id}/add_note", "research_add_note_project"),
    ("POST", "/projects/{aggregate_id}/batch", "research_batch_project"),
    *(
        (method, path.format(c=c), op_id.format(c=c))
        for c in ("sections", "notes", "findings")
        for method, path, op_id in (
            ("POST", "/projects/{{aggregate_id}}/{c}", "research_create_{c}"),
            ("GET", "/projects/{{aggregate_id}}/{c}/{{item_id}}", "research_get_{c}"),
            ("PATCH", "/projects/{{aggregate_id}}/{c}/{{item_id}}", "research_update_{c}"),
            ("DELETE", "/projects/{{aggregate_id}}/{c}/{{item_id}}", "research_delete_{c}"),
            ("PUT", "/projects/{{aggregate_id}}/{c}/{{item_id}}/verdict", "research_set_verdict_{c}"),
            ("POST", "/projects/{{aggregate_id}}/{c}/{{item_id}}/move", "research_move_{c}"),
        )
    ),
    ("POST", "/projects/{aggregate_id}/notes/{item_id}/reparent", "research_reparent_notes"),
    ("POST", "/projects/{aggregate_id}/sections/{item_id}/lock_section", "research_lock_section_sections"),
    ("POST", "/projects/{aggregate_id}/sections/{item_id}/sneaky_lock", "research_sneaky_lock_sections"),
}

CASES = [(estimate_domain, ESTIMATE_ROUTES), (research_domain, RESEARCH_ROUTES)]


def _app(module) -> FastAPI:
    return make_app(module.domain, DomainService(module.domain, InMemoryStore(), AllowAllAuthorizer()))


def _operations(schema: dict) -> dict[str, tuple[str, str, dict]]:
    return {
        o["operationId"]: (method.upper(), path, o)
        for path, ops in schema["paths"].items()
        for method, o in ops.items()
    }


@pytest.mark.parametrize(("module", "expected"), CASES)
def test_the_route_table_and_operation_ids_are_stable(module, expected):
    """Snapshot: tool names generated from these ids must not churn (R33)."""
    ops = _operations(_app(module).openapi())
    assert {(m, p, op_id) for op_id, (m, p, _) in ops.items()} == expected


@pytest.mark.parametrize(("module", "expected"), CASES)
def test_every_route_declares_its_contract(module, expected):
    """R24's route-table test: each route has a response model, a tag, a summary, the error envelope on
    its 4xx responses and an x-domain-state block naming its primitive."""
    service = DomainService(module.domain, InMemoryStore(), AllowAllAuthorizer())
    routes = build_router(module.domain, service, principal_from_header).routes
    assert len(routes) == len(expected)
    assert all(isinstance(r, APIRoute) for r in routes)
    schema = make_app(module.domain, service).openapi()
    for route in routes:
        assert route.response_model is not None, route.path
    for op_id, (method, _, o) in _operations(schema).items():
        assert o["tags"] and o["summary"], op_id
        ext = o["x-domain-state"]
        assert ext["aggregate"] in module.domain.types
        assert ext["op"]
        codes = [c for c in o["responses"] if c.startswith("4")]
        assert "404" in codes and "422" in codes, op_id
        for code in codes:
            ref = o["responses"][code]["content"]["application/json"]["schema"]["$ref"]
            assert ref.endswith("/ErrorEnvelope"), (op_id, code)
        if method == "GET":
            assert "concurrency" not in ext
        else:
            assert ext["concurrency"] in ("strict", "commutative"), op_id
            assert {"403", "409", "428"} <= set(codes), op_id
    assert schema["info"]["x-domain-state"]["domain"] == module.domain.name


def test_concurrency_and_roles_in_the_extension_match_the_domain():
    ops = _operations(_app(research_domain).openapi())
    ext = {op_id: o["x-domain-state"] for op_id, (_, _, o) in ops.items()}
    assert ext["research_create_sections"] == {
        "aggregate": "project",
        "op": "create",
        "concurrency": "commutative",
        "collection": "sections",
    }
    assert ext["research_update_sections"]["concurrency"] == "strict"
    assert ext["research_set_verdict_notes"]["concurrency"] == "commutative"
    assert ext["research_add_note_project"] == {
        "aggregate": "project",
        "op": "verb",
        "concurrency": "commutative",
        "verb": "add_note",
    }
    assert ext["research_lock_section_sections"]["roles"] == ["editor"]
    assert ext["research_lock_section_sections"]["elevated"] is True
    assert ext["research_delete_notes"]["roles"] == ["owner"]
    assert ext["research_transition_project"]["transitions"] == {"submit": "any", "publish": ["owner"]}
    assert ext["research_batch_project"]["concurrency"] == "strict"


def test_request_schemas_are_distinct_named_models_with_field_classes():
    schema = _app(estimate_domain).openapi()
    components = schema["components"]["schemas"]
    ops = _operations(schema)
    body_ref = ops["estimating_update_line_items"][2]["requestBody"]["content"]["application/json"]["schema"]["$ref"]
    assert body_ref.endswith("/EstimatingUpdateLineItemsRequest")
    request = components["EstimatingUpdateLineItemsRequest"]
    assert request["properties"]["patch"]["$ref"].endswith("/LineItemPatch")
    assert {"op_id", "base_version", "reason", "dry_run", "patch"} == set(request["properties"])
    assert request["additionalProperties"] is False
    create = components["LineItemCreate"]
    assert create["properties"]["approved_by"]["x-field-class"] == "guarded"
    assert create["properties"]["approved_by"]["x-roles"] == ["editor", "owner"]
    assert "total" not in create["properties"] and "id" not in create["properties"]
    read = components["LineItemRead"]
    assert read["properties"]["item"]["$ref"].endswith("/LineItem")
    assert components["LineItem"]["properties"]["total"]["x-field-class"] == "derived"
    verb = components["EstimatingMarkNotNeededLineItemsRequest"]
    assert verb["properties"]["args"]["$ref"].endswith("/NotNeededArgs")
    assert "args" in verb["required"]
    assert "args" not in components["EstimatingRestoreLineItemsRequest"]["properties"]
    assert ops["estimating_mark_not_needed_line_items"][2]["summary"] == (
        "Mark a line item not needed and record why, in one step."
    )
    assert components["EstimatingTransitionLineItemsRequest"]["properties"]["name"]["enum"] == [
        "defer",
        "drop",
        "restore",
        "lock",
        "unlock",
    ]


# --- build-time refusals ------------------------------------------------------------------------


def _service(domain: Domain) -> DomainService:
    return DomainService(domain, InMemoryStore(), AllowAllAuthorizer())


def test_a_verb_that_shadows_a_generated_route_is_refused_at_build_time():
    d = Domain("clash", roles=["owner"])

    class Thing(Item):
        title: str = ""

    class Box(Aggregate):
        things: list[Thing] = Field(default_factory=list)

    boxes = d.aggregate(Box, name="box")

    @boxes.verb(collection="things")
    def move(draft, args) -> None:
        """Shadows the generated move route."""

    with pytest.raises(ValueError, match="clashes with a generated route"):
        build_router(d, _service(d), principal_from_header)


def test_duplicate_operation_ids_are_refused_at_build_time():
    """Two aggregate types with a same-named collection would mint the same tool names."""
    d = Domain("dupes", roles=["owner"])

    class Note(Item):
        title: str = ""

    class A(Aggregate):
        notes: list[Note] = Field(default_factory=list)

    class B(Aggregate):
        notes: list[Note] = Field(default_factory=list)

    d.aggregate(A, name="a")
    d.aggregate(B, name="b")
    with pytest.raises(ValueError, match="duplicate operation ids"):
        build_router(d, _service(d), principal_from_header)


@pytest.mark.filterwarnings("error")
def test_domain_openapi_refuses_duplicate_ids_across_routers():
    """Refused from the routes, before FastAPI generates a schema (and warns once per duplicate)."""
    app = FastAPI()
    for prefix in ("/v1", "/v2"):
        app.include_router(
            build_router(estimate_domain.domain, _service(estimate_domain.domain), principal_from_header),
            prefix=prefix,
        )
    with pytest.raises(ValueError, match="duplicate operation ids"):
        domain_openapi(app, estimate_domain.domain)


def test_fastapi_stays_out_of_the_core():
    """Importing every core module in a fresh interpreter must not import FastAPI (design ground rules)."""
    import pkgutil
    import subprocess
    import sys

    import domain_state

    core = [
        m.name
        for m in pkgutil.walk_packages(domain_state.__path__, "domain_state.")
        if not m.name.startswith(("domain_state.fastapi", "domain_state.testing"))
    ]
    script = (
        "import importlib, sys\n"
        f"for name in {core!r}:\n"
        "    importlib.import_module(name)\n"
        "print(sorted(m for m in sys.modules if m.split('.')[0] in ('fastapi', 'starlette')))\n"
    )
    out = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "[]"


# --- every mutation route, over HTTP ------------------------------------------------------------


async def test_estimate_mutation_routes(http, estimate_id):
    base = f"/estimates/{estimate_id}"
    root = await http.patch(base, json=op(base_version=1, patch={"tax_rate": 0.5}))
    assert root.status_code == 200, root.text
    assert root.json()["derived_stale"] == ["totals"]
    a = await http.post(f"{base}/line_items", json=op(data={"title": "A", "cost": {"labor": 10}}))
    b = await http.post(f"{base}/line_items", json=op(data={"title": "B"}))
    a_id, b_id = a.json()["changed"][0]["id"], b.json()["changed"][0]["id"]
    version = b.json()["version"]

    moved = await http.post(f"{base}/line_items/{b_id}/move", json=op(base_version=version))
    assert moved.status_code == 200, moved.text
    outline = (await http.get(f"{base}/outline")).json()
    assert [i["id"] for i in outline["items"]] == [b_id, a_id]

    dropped = await http.post(
        f"{base}/line_items/{a_id}/mark_not_needed",
        json=op(base_version=moved.json()["version"], args={"reason": "dup"}),
    )
    assert dropped.status_code == 200, dropped.text
    assert dropped.json()["changed"][0]["item"]["status"] == "not_needed"
    restored = await http.post(f"{base}/line_items/{a_id}/restore", json=op(base_version=dropped.json()["version"]))
    assert restored.json()["changed"][0]["item"]["not_needed_reason"] is None
    agent_approve = await http.post(
        f"{base}/line_items/{a_id}/approve", json=op(base_version=restored.json()["version"]), headers=as_("agent")
    )
    assert agent_approve.status_code == 403
    approved = await http.post(f"{base}/line_items/{a_id}/approve", json=op(base_version=restored.json()["version"]))
    assert approved.json()["changed"][0]["item"]["approved_by"] == "u-owner"

    locked = await http.post(
        f"{base}/line_items/{a_id}/transition", json=op(base_version=approved.json()["version"], name="lock")
    )
    assert locked.json()["changed"][0]["item"]["status"] == "locked"

    dismissed = await http.put(f"{base}/line_items/{b_id}/verdict", json=op(verdict="dismissed", reason="dup"))
    assert dismissed.status_code == 200
    assert dismissed.json()["changed"][0]["item"]["verdict"] == "dismissed"
    assert dismissed.json()["changed"][0]["item"]["verdict_reason"] == "dup"
    frame = (await http.get(f"{base}/history", params={"item_id": b_id})).json()[-1]
    assert frame["reason"] == "dup"

    current = '"' + str(dismissed.json()["version"]) + '"'
    agent_delete = await http.request(
        "DELETE", f"{base}/line_items/{b_id}", headers={**as_("agent"), "Idempotency-Key": "del-1", "If-Match": current}
    )
    assert agent_delete.status_code == 403
    deleted = await http.request(
        "DELETE", f"{base}/line_items/{b_id}", headers={"Idempotency-Key": "del-2", "If-Match": current}
    )
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["changed"] == [{"collection": "line_items", "id": b_id, "item": None}]


async def test_research_mutation_routes(rhttp, project_id):
    base = f"/projects/{project_id}"
    s1 = (await rhttp.post(f"{base}/sections", json=op(data={"title": "S1"}))).json()["changed"][0]["id"]
    s2 = (await rhttp.post(f"{base}/sections", json=op(data={"title": "S2"}))).json()["changed"][0]["id"]
    added = await rhttp.post(f"{base}/add_note", json=op(args={"section_id": s1, "title": "N"}), headers=as_("agent"))
    assert added.status_code == 200, added.text
    note_id = added.json()["changed"][0]["id"]
    version = added.json()["version"]
    reparented = await rhttp.post(f"{base}/notes/{note_id}/reparent", json=op(base_version=version, parent_id=s2))
    assert reparented.status_code == 200, reparented.text
    assert reparented.json()["changed"][0]["item"]["parent_id"] == s2
    version = reparented.json()["version"]

    sneaky = await rhttp.post(f"{base}/sections/{s1}/sneaky_lock", json=op(base_version=version), headers=as_("editor"))
    assert sneaky.status_code == 403
    locked = await rhttp.post(
        f"{base}/sections/{s1}/lock_section", json=op(base_version=version), headers=as_("editor")
    )
    assert locked.json()["changed"][0]["item"]["locked_by"] == "u-editor"
    version = locked.json()["version"]

    submitted = await rhttp.post(f"{base}/transition", json=op(base_version=version, name="submit"))
    assert submitted.status_code == 200, submitted.text
    assert submitted.json()["changed"] == [
        {"collection": None, "id": project_id, "item": submitted.json()["changed"][0]["item"]}
    ]
    assert submitted.json()["changed"][0]["item"]["status"] == "in_review"
    agent_publish = await rhttp.post(
        f"{base}/transition", json=op(base_version=submitted.json()["version"], name="publish"), headers=as_("agent")
    )
    assert agent_publish.status_code == 409
    assert agent_publish.json()["error"]["code"] == "transition_not_allowed"


async def test_batch_with_aliases_over_http(rhttp, project_id):
    body = op(
        ops=[
            {"op": "create", "collection": "sections", "alias": "$s", "data": {"title": "S"}},
            {"op": "create", "collection": "notes", "alias": "$n", "parent_id": "$s", "data": {"title": "N"}},
            {"op": "update", "collection": "notes", "item_id": "$n", "patch": {"see_also": "$s"}},
        ],
        base_version=1,
    )
    resp = await rhttp.post(f"/projects/{project_id}/batch", json=body)
    assert resp.status_code == 200, resp.text
    result = resp.json()
    assert result["version"] == 2
    assert set(result["aliases"]) == {"$s", "$n"}
    note = (await rhttp.get(f"/projects/{project_id}/notes/{result['aliases']['$n']}")).json()["item"]
    assert note["see_also"] == result["aliases"]["$s"]
    replay = await rhttp.post(f"/projects/{project_id}/batch", json=body)
    assert replay.json() == result
    empty = await rhttp.post(f"/projects/{project_id}/batch", json=op(ops=[]))
    assert empty.status_code == 422
    assert empty.json()["error"]["field"] == "ops"
    unknown_op = await rhttp.post(f"/projects/{project_id}/batch", json=op(ops=[{"op": "explode"}]))
    assert unknown_op.status_code == 422


def test_patch_schemas_carry_field_classes_and_roles():
    """A generated tool for update_line_items must show which patch fields are guarded, and for whom."""
    components = _app(estimate_domain).openapi()["components"]["schemas"]
    patch = components["LineItemPatch"]["properties"]
    assert patch["approved_by"]["x-field-class"] == "guarded"
    assert patch["approved_by"]["x-roles"] == ["editor", "owner"]
    assert patch["title"]["x-field-class"] == "open"
    assert "x-roles" not in patch["title"]
    assert components["EstimatePatch"]["properties"]["title"]["x-field-class"] == "open"
    assert "required" not in components["LineItemPatch"]  # still a merge patch: omitted = unchanged
