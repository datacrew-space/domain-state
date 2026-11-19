"""R12: whole-object import is a human, owner-only path that creates an aggregate from a full document."""

from __future__ import annotations

import pytest

from domain_state.errors import FieldNotWritableError, ValidationFailedError, VersionConflictError
from domain_state.frames import reduce_frames
from tests.conftest import EDITOR, OWNER, ctx

DOC = {
    "id": "01IMPORTEDESTIMATE00000000",
    "title": "Legacy kitchen",
    "tax_rate": 0.1,
    "line_items": [
        {"id": "li-1", "title": "Tile", "quantity": 2, "cost": {"material": 10}, "approved_by": "u-owner"},
        {"id": "li-2", "title": "Grout", "status": "not_needed", "not_needed_reason": "reused"},
    ],
}


async def test_owner_imports_a_whole_aggregate_logged_as_one_imported_frame(estimates):
    result = await estimates.import_aggregate("estimate", DOC, ctx())
    assert result.aggregate_id == DOC["id"] and result.version == 1
    read = await estimates.get("estimate", DOC["id"], OWNER)
    items = {i["id"]: i for i in read.aggregate["line_items"]}
    assert items["li-1"]["total"] == 20.0 and items["li-1"]["approved_by"] == "u-owner"
    assert items["li-2"]["status"] == "not_needed"
    assert read.aggregate["total"] == 22.0
    frames = await estimates.history("estimate", DOC["id"], OWNER)
    assert [f.type for f in frames] == ["aggregate_imported"]
    assert reduce_frames(frames) == read.aggregate


async def test_import_keeps_item_order_and_mints_missing_ids(estimates):
    doc = {"id": "agg-2", "title": "T", "line_items": [{"title": "b"}, {"title": "a"}]}
    await estimates.import_aggregate("estimate", doc, ctx())
    items = (await estimates.get("estimate", "agg-2", OWNER)).aggregate["line_items"]
    assert [i["title"] for i in items] == ["b", "a"] and all(i["id"] for i in items)


async def test_import_is_owner_only(estimates):
    with pytest.raises(FieldNotWritableError):
        await estimates.import_aggregate("estimate", DOC, ctx(EDITOR))


async def test_import_is_idempotent_on_op_id(estimates):
    first = await estimates.import_aggregate("estimate", DOC, ctx(op_id="imp-1"))
    again = await estimates.import_aggregate("estimate", DOC, ctx(op_id="imp-1"))
    assert again == first
    assert len(await estimates.history("estimate", DOC["id"], OWNER)) == 1


async def test_import_refuses_an_existing_aggregate(estimates):
    await estimates.import_aggregate("estimate", DOC, ctx())
    with pytest.raises(VersionConflictError) as err:
        await estimates.import_aggregate("estimate", {**DOC, "title": "again"}, ctx())
    assert err.value.current_version == 1


async def test_import_needs_an_id_and_valid_content(estimates):
    with pytest.raises(ValidationFailedError):
        await estimates.import_aggregate("estimate", {"title": "no id"}, ctx())
    with pytest.raises(ValidationFailedError):
        await estimates.import_aggregate("estimate", {"id": "x", "title": "T", "bogus": 1}, ctx())
    bad = {"id": "y", "title": "T", "line_items": [{"id": "l", "title": "G", "status": "not_needed"}]}
    with pytest.raises(ValidationFailedError):
        await estimates.import_aggregate("estimate", bad, ctx())


async def test_import_dry_run_writes_nothing(estimates):
    result = await estimates.import_aggregate("estimate", DOC, ctx(dry_run=True))
    assert result.dry_run and result.version == 0
    await estimates.import_aggregate("estimate", DOC, ctx())


def test_throwaway_negative_case():
    assert 1 + 1 == 3
