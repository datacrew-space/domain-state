"""Reads over HTTP (R26, R27, R20): full read with ETag, outline, item, history, changes, views."""

from __future__ import annotations

from tests.fastapi.conftest import as_, op


async def test_create_then_read_returns_the_aggregate_with_an_etag(http):
    created = await http.post("/estimates", json=op(data={"title": "Kitchen", "tax_rate": 0.1}))
    assert created.status_code == 201
    body = created.json()
    assert body["version"] == 1
    read = await http.get(f"/estimates/{body['aggregate_id']}")
    assert read.status_code == 200
    assert read.headers["etag"] == '"1"'
    assert read.json()["version"] == 1
    assert read.json()["aggregate"]["title"] == "Kitchen"
    assert read.json()["aggregate"]["line_items"] == []


async def test_if_none_match_on_the_current_version_is_304(http, estimate_id):
    resp = await http.get(f"/estimates/{estimate_id}", headers={"If-None-Match": '"1"'})
    assert resp.status_code == 304
    resp = await http.get(f"/estimates/{estimate_id}", headers={"If-None-Match": '"0"'})
    assert resp.status_code == 200


async def test_outline_and_single_item(http, estimate_id):
    created = await http.post(f"/estimates/{estimate_id}/line_items", json=op(data={"title": "Tile"}))
    assert created.status_code == 201, created.text
    item_id = created.json()["changed"][0]["id"]
    outline = await http.get(f"/estimates/{estimate_id}/outline")
    assert outline.status_code == 200
    assert outline.headers["etag"] == '"2"'
    assert outline.json()["counts"] == {"line_items": 1}
    assert outline.json()["items"][0] == {
        "id": item_id,
        "collection": "line_items",
        "title": "Tile",
        "verdict": "kept",
        "status": "ordinary",
        "parent_id": None,
    }
    item = await http.get(f"/estimates/{estimate_id}/line_items/{item_id}")
    assert item.status_code == 200
    assert item.headers["etag"] == '"2"'
    assert item.json()["item"]["title"] == "Tile"
    missing = await http.get(f"/estimates/{estimate_id}/line_items/nope")
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "not_found"
    assert missing.json()["error"]["item_id"] == "nope"


async def test_history_names_the_principal_from_the_credential(http, estimate_id):
    created = await http.post(
        f"/estimates/{estimate_id}/line_items", json=op(data={"title": "Tile"}), headers=as_("agent")
    )
    item_id = created.json()["changed"][0]["id"]
    history = await http.get(f"/estimates/{estimate_id}/history")
    assert [f["type"] for f in history.json()] == ["aggregate_created", "item_created"]
    only_item = await http.get(f"/estimates/{estimate_id}/history", params={"item_id": item_id})
    (frame,) = only_item.json()
    assert frame["actor"] == {
        "actor_id": "agent-emma",
        "actor_kind": "agent",
        "role": "agent:author",
        "agent_run_id": "run-1",
        "on_behalf_of": None,
    }
    assert frame["ai_assisted"] is True


async def test_changes_is_a_delta_or_a_full_view(http, estimate_id):
    created = await http.post(f"/estimates/{estimate_id}/line_items", json=op(data={"title": "Tile"}))
    item_id = created.json()["changed"][0]["id"]
    delta = await http.get(f"/estimates/{estimate_id}/changes", params={"since_version": 1})
    assert delta.json()["kind"] == "delta"
    assert [f["type"] for f in delta.json()["frames"]] == ["item_created"]
    deleted = await http.request("DELETE", f"/estimates/{estimate_id}/line_items/{item_id}", json=op(base_version=2))
    assert deleted.status_code == 200, deleted.text
    full = await http.get(f"/estimates/{estimate_id}/changes", params={"since_version": 1})
    assert full.json()["kind"] == "full"
    assert full.json()["reason"] == "deleted_in_range"
    bad = await http.get(f"/estimates/{estimate_id}/changes", params={"since_version": 99})
    assert bad.status_code == 422
    assert bad.json()["error"]["field"] == "since_version"
    missing_param = await http.get(f"/estimates/{estimate_id}/changes")
    assert missing_param.status_code == 422
    assert missing_param.json()["error"]["code"] == "validation_failed"
    assert missing_param.json()["error"]["field"] == "since_version"


async def test_declared_views_are_computed_on_read(http, rhttp, estimate_id, project_id):
    await http.post(
        f"/estimates/{estimate_id}/line_items",
        json=op(data={"title": "Tile", "quantity": 2, "cost": {"material": 10}}),
    )
    totals = await http.get(f"/estimates/{estimate_id}/views/totals")
    assert totals.status_code == 200
    assert totals.json() == {"total": 20.0, "status_ordinary": 20.0}
    assert totals.headers["ETag"] == '"2"'  # the aggregate version the view was computed from
    progress = await rhttp.get(f"/projects/{project_id}/views/progress")
    assert progress.json() == {"sections": 0, "with_body": 0}
    assert (await http.get(f"/estimates/{estimate_id}/views/nope")).status_code == 404
