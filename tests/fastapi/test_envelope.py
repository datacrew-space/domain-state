"""The mutation request envelope over HTTP (R13, R15, R17): op_id / Idempotency-Key, base_version / If-Match,
dry_run and 201 vs 200, idempotent replay, and truthful attribution (R21)."""

from __future__ import annotations

import pytest

from tests.fastapi.conftest import as_, op


async def _item(http, estimate_id: str, **data) -> tuple[str, int]:
    resp = await http.post(f"/estimates/{estimate_id}/line_items", json=op(data={"title": "Tile", **data}))
    assert resp.status_code == 201, resp.text
    return resp.json()["changed"][0]["id"], resp.json()["version"]


async def test_op_id_may_come_from_the_idempotency_key_header(http, estimate_id):
    resp = await http.post(
        f"/estimates/{estimate_id}/line_items", json={"data": {"title": "Tile"}}, headers={"Idempotency-Key": "k-1"}
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["op_id"] == "k-1"


async def test_op_id_in_body_and_header_must_agree(http, estimate_id):
    same = await http.post(
        f"/estimates/{estimate_id}/line_items",
        json={"op_id": "k-1", "data": {"title": "Tile"}},
        headers={"Idempotency-Key": "k-1"},
    )
    assert same.status_code == 201
    differ = await http.post(
        f"/estimates/{estimate_id}/line_items",
        json={"op_id": "k-2", "data": {"title": "Tile"}},
        headers={"Idempotency-Key": "k-3"},
    )
    assert differ.status_code == 422
    assert differ.json()["error"]["code"] == "validation_failed"
    assert differ.json()["error"]["field"] == "op_id"


async def test_a_mutation_without_any_op_id_is_refused_with_a_hint(http, estimate_id):
    resp = await http.post(f"/estimates/{estimate_id}/line_items", json={"data": {"title": "Tile"}})
    assert resp.status_code == 422
    error = resp.json()["error"]
    assert error["code"] == "validation_failed"
    assert error["field"] == "op_id"
    assert "Idempotency-Key" in error["hint"]
    assert (await http.get(f"/estimates/{estimate_id}/outline")).json()["counts"] == {"line_items": 0}


@pytest.mark.parametrize("if_match", ['"2"', "2", 'W/"2"'])
async def test_base_version_may_come_from_if_match(http, estimate_id, if_match):
    item_id, version = await _item(http, estimate_id)
    assert version == 2
    resp = await http.patch(
        f"/estimates/{estimate_id}/line_items/{item_id}",
        json=op(patch={"title": "Grout"}),
        headers={"If-Match": if_match},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["version"] == 3
    assert resp.headers["etag"] == '"3"'


async def test_base_version_in_body_and_if_match_must_agree(http, estimate_id):
    item_id, _ = await _item(http, estimate_id)
    resp = await http.patch(
        f"/estimates/{estimate_id}/line_items/{item_id}",
        json=op(patch={"title": "Grout"}, base_version=2),
        headers={"If-Match": '"1"'},
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["field"] == "base_version"
    garbage = await http.patch(
        f"/estimates/{estimate_id}/line_items/{item_id}", json=op(patch={"title": "G"}), headers={"If-Match": "*"}
    )
    assert garbage.status_code == 422
    assert garbage.json()["error"]["field"] == "If-Match"


async def test_a_strict_op_without_base_version_is_428(http, estimate_id):
    item_id, _ = await _item(http, estimate_id)
    resp = await http.patch(f"/estimates/{estimate_id}/line_items/{item_id}", json=op(patch={"title": "Grout"}))
    assert resp.status_code == 428
    error = resp.json()["error"]
    assert error["code"] == "version_required"
    assert error["current_version"] == 2
    assert error["hint"]


async def test_creates_are_201_and_dry_runs_are_200_and_write_nothing(http, estimate_id):
    dry = await http.post(f"/estimates/{estimate_id}/line_items", json=op(data={"title": "Tile"}, dry_run=True))
    assert dry.status_code == 200
    assert dry.json()["dry_run"] is True
    assert dry.json()["version"] == 1
    assert "etag" not in dry.headers
    assert (await http.get(f"/estimates/{estimate_id}/outline")).json()["counts"] == {"line_items": 0}
    dry_aggregate = await http.post("/estimates", json=op(data={"title": "X"}, dry_run=True))
    assert dry_aggregate.status_code == 200
    assert dry_aggregate.json()["dry_run"] is True
    assert (await http.get(f"/estimates/{dry_aggregate.json()['aggregate_id']}")).status_code == 404


async def test_replaying_an_op_id_over_http_returns_the_original_response(http, estimate_id):
    body = {"op_id": "tool-call-7", "data": {"title": "Tile"}}
    first = await http.post(f"/estimates/{estimate_id}/line_items", json=body)
    again = await http.post(f"/estimates/{estimate_id}/line_items", json=body)
    assert again.status_code == first.status_code == 201
    assert again.json() == first.json()
    assert (await http.get(f"/estimates/{estimate_id}/outline")).json()["counts"] == {"line_items": 1}
    history = (await http.get(f"/estimates/{estimate_id}/history")).json()
    assert [f["type"] for f in history] == ["aggregate_created", "item_created"]
    different = await http.post(
        f"/estimates/{estimate_id}/line_items", json={"op_id": "tool-call-7", "data": {"title": "Grout"}}
    )
    assert different.status_code == 409
    assert different.json()["error"]["code"] == "idempotency_mismatch"


async def test_forged_attribution_fields_are_refused_and_never_recorded(http, estimate_id):
    in_payload = await http.post(
        f"/estimates/{estimate_id}/line_items",
        json=op(data={"title": "Tile", "created_by": "mallory", "actor_kind": "human"}),
        headers=as_("agent"),
    )
    assert in_payload.status_code == 422
    assert in_payload.json()["error"]["code"] == "validation_failed"
    in_envelope = await http.post(
        f"/estimates/{estimate_id}/line_items",
        json=op(data={"title": "Tile"}, actor_kind="human", actor_id="u-owner", version=9),
        headers=as_("agent"),
    )
    assert in_envelope.status_code == 422
    forged_id = await http.post(
        f"/estimates/{estimate_id}/line_items", json=op(data={"title": "Tile", "id": "mine"}), headers=as_("agent")
    )
    assert forged_id.status_code == 403
    assert forged_id.json()["error"]["code"] == "field_not_writable"
    assert forged_id.json()["error"]["field"] == "id"
    ok = await http.post(f"/estimates/{estimate_id}/line_items", json=op(data={"title": "Tile"}), headers=as_("agent"))
    assert ok.json()["changed"][0]["id"] != "mine"
    frames = (await http.get(f"/estimates/{estimate_id}/history")).json()
    assert frames[-1]["actor"]["actor_kind"] == "agent"
    assert frames[-1]["actor"]["actor_id"] == "agent-emma"
    assert len(frames) == 2


async def test_timestamps_and_versions_in_a_patch_are_refused(http, estimate_id):
    item_id, _ = await _item(http, estimate_id)
    resp = await http.patch(
        f"/estimates/{estimate_id}/line_items/{item_id}", json=op(base_version=2, patch={"total": 99, "title": "x"})
    )
    assert resp.status_code == 403
    assert resp.json()["error"]["field"] == "total"
    resp = await http.patch(
        f"/estimates/{estimate_id}/line_items/{item_id}", json=op(base_version=2, patch={"created_at": "2020-01-01"})
    )
    assert resp.status_code == 422
