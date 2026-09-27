"""Item and aggregate operations through DomainService (R1-R3, R11, R14)."""

from __future__ import annotations

import pytest

from domain_state.errors import FieldNotWritableError, NotFoundError, RefBrokenError, ValidationFailedError
from domain_state.model import Verdict
from tests.conftest import AGENT, EDITOR, OWNER, ctx


async def test_create_aggregate_mints_id_and_starts_at_version_1(estimates):
    result = await estimates.create("estimate", {"title": "Kitchen"}, ctx())
    assert len(result.aggregate_id) == 26
    assert result.version == 1
    read = await estimates.get("estimate", result.aggregate_id, OWNER)
    assert read.version == 1
    assert read.aggregate["title"] == "Kitchen"
    assert read.aggregate["line_items"] == []
    assert read.aggregate["id"] == result.aggregate_id


async def test_caller_cannot_supply_ids(estimates, estimate):
    with pytest.raises(FieldNotWritableError):
        await estimates.create("estimate", {"title": "x", "id": "mine"}, ctx())
    with pytest.raises(FieldNotWritableError):
        await estimates.create_item("estimate", estimate, "line_items", {"title": "t", "id": "mine"}, ctx())


async def test_create_item_mints_id_and_returns_new_version_and_item(estimates, estimate):
    result = await estimates.create_item("estimate", estimate, "line_items", {"title": "Tile"}, ctx())
    assert result.version == 2
    [changed] = [c for c in result.changed if c.collection == "line_items"]
    assert len(changed.id) == 26
    assert changed.item["title"] == "Tile"
    assert changed.item["status"] == "ordinary"
    assert changed.item["verdict"] == "kept"


async def test_update_item_applies_a_merge_patch(estimates, estimate):
    created = await estimates.create_item(
        "estimate", estimate, "line_items", {"title": "Tile", "cost": {"material": 10}}, ctx()
    )
    item_id = created.changed[0].id
    result = await estimates.update_item(
        "estimate", estimate, "line_items", item_id, {"cost": {"labor": 5}, "quantity": 2}, ctx(base_version=2)
    )
    item = (await estimates.get_item("estimate", estimate, "line_items", item_id, OWNER)).item
    assert item["cost"] == {"material": 10.0, "labor": 5.0}
    assert item["total"] == 30.0
    assert result.version == 3


async def test_unknown_item_or_collection_is_not_found(estimates, estimate):
    with pytest.raises(NotFoundError):
        await estimates.update_item("estimate", estimate, "line_items", "nope", {"title": "x"}, ctx(base_version=1))
    with pytest.raises(NotFoundError):
        await estimates.create_item("estimate", estimate, "rooms", {"title": "x"}, ctx())
    with pytest.raises(NotFoundError):
        await estimates.get("estimate", "no-such-aggregate", OWNER)


async def test_set_verdict_dismisses_and_restores_without_deleting(estimates, estimate):
    item_id = (await estimates.create_item("estimate", estimate, "line_items", {"title": "T"}, ctx())).changed[0].id
    await estimates.set_verdict("estimate", estimate, "line_items", item_id, Verdict.dismissed, ctx(), reason="dup")
    item = (await estimates.get_item("estimate", estimate, "line_items", item_id, OWNER)).item
    assert item["verdict"] == "dismissed" and item["verdict_reason"] == "dup"
    await estimates.set_verdict("estimate", estimate, "line_items", item_id, Verdict.kept, ctx())
    item = (await estimates.get_item("estimate", estimate, "line_items", item_id, OWNER)).item
    assert item["verdict"] == "kept"


async def _titles(service, type_name, aggregate_id, collection):
    read = await service.get(type_name, aggregate_id, OWNER)
    return [i["title"] for i in read.aggregate[collection]]


async def test_move_reorders_by_id_not_index(research, project):
    ids = {}
    for title in ("a", "b", "c"):
        ids[title] = (await research.create_item("project", project, "sections", {"title": title}, ctx())).changed[0].id
    v = (await research.get("project", project, OWNER)).version
    await research.move("project", project, "sections", ids["c"], ctx(base_version=v), after_id=ids["a"])
    assert await _titles(research, "project", project, "sections") == ["a", "c", "b"]
    await research.move("project", project, "sections", ids["b"], ctx(base_version=v + 1))
    assert await _titles(research, "project", project, "sections") == ["b", "a", "c"]
    await research.move("project", project, "sections", ids["b"], ctx(base_version=v + 2), before_id=ids["c"])
    assert await _titles(research, "project", project, "sections") == ["a", "b", "c"]


async def test_reparent_moves_an_item_to_another_parent_and_validates_the_parent(research, project):
    s1 = (await research.create_item("project", project, "sections", {"title": "s1"}, ctx())).changed[0].id
    s2 = (await research.create_item("project", project, "sections", {"title": "s2"}, ctx())).changed[0].id
    note = (await research.create_item("project", project, "notes", {"title": "n"}, ctx(), parent_id=s1)).changed[0]
    assert note.item["parent_id"] == s1
    v = (await research.get("project", project, OWNER)).version
    await research.reparent("project", project, "notes", note.id, s2, ctx(base_version=v))
    assert (await research.get_item("project", project, "notes", note.id, OWNER)).item["parent_id"] == s2
    with pytest.raises(RefBrokenError):
        await research.reparent("project", project, "notes", note.id, "ghost", ctx(base_version=v + 1))
    with pytest.raises(ValidationFailedError):
        await research.create_item("project", project, "sections", {"title": "x"}, ctx(), parent_id=s1)


async def test_update_root_patches_the_aggregate_fields(estimates, estimate):
    await estimates.update_root("estimate", estimate, {"tax_rate": 0.1}, ctx(base_version=1))
    read = await estimates.get("estimate", estimate, OWNER)
    assert read.aggregate["tax_rate"] == 0.1
    with pytest.raises(FieldNotWritableError):
        await estimates.update_root("estimate", estimate, {"line_items": []}, ctx(base_version=2))


async def test_hard_delete_needs_owner_and_no_references(research, project):
    s1 = (await research.create_item("project", project, "sections", {"title": "s1"}, ctx())).changed[0].id
    await research.create_item("project", project, "notes", {"title": "n", "see_also": s1}, ctx())
    v = (await research.get("project", project, OWNER)).version
    with pytest.raises(FieldNotWritableError):
        await research.delete_item("project", project, "sections", s1, ctx(EDITOR, base_version=v))
    with pytest.raises(RefBrokenError) as err:
        await research.delete_item("project", project, "sections", s1, ctx(OWNER, base_version=v))
    assert "notes" in err.value.message
    s2 = (await research.create_item("project", project, "sections", {"title": "s2"}, ctx())).changed[0].id
    result = await research.delete_item("project", project, "sections", s2, ctx(OWNER, base_version=v + 1))
    assert result.changed[0].item is None
    with pytest.raises(NotFoundError):
        await research.get_item("project", project, "sections", s2, OWNER)


async def test_ref_fields_are_validated_on_write(research, project):
    with pytest.raises(RefBrokenError) as err:
        await research.create_item("project", project, "notes", {"title": "n", "see_also": "ghost"}, ctx())
    assert err.value.field == "see_also"


async def test_outline_lists_ids_titles_statuses_and_counts(estimates, estimate):
    await estimates.create_item("estimate", estimate, "line_items", {"title": "Tile"}, ctx())
    outline = await estimates.outline("estimate", estimate, AGENT)
    assert outline.counts == {"line_items": 1}
    [entry] = outline.items
    assert entry.title == "Tile" and entry.status == "ordinary" and entry.verdict == "kept"


async def test_derived_views_are_computed_on_read_and_reported_stale(research, project):
    result = await research.create_item("project", project, "sections", {"title": "s", "body": "x"}, ctx())
    assert result.derived_stale == ["progress"]
    view = await research.view("project", project, "progress", OWNER)
    assert (view.value, view.version, view.view) == ({"sections": 1, "with_body": 1}, 2, "progress")
    root_only = await research.update_root("project", project, {"title": "T2"}, ctx(base_version=2))
    assert root_only.derived_stale == []
