"""The example domain behaves as examples/README.md says."""

from __future__ import annotations

import pytest

from domain_state.errors import FieldNotWritableError, GuardFailedError
from tests.conftest import AGENT, EDITOR, OWNER, ctx


async def test_totals_are_derived_and_exclude_not_needed_items(estimates, estimate):
    a = (
        (
            await estimates.create_item(
                "estimate",
                estimate,
                "line_items",
                {"title": "Tile", "quantity": 2, "cost": {"material": 10, "labor": 5}},
                ctx(),
            )
        )
        .changed[0]
        .id
    )
    await estimates.create_item("estimate", estimate, "line_items", {"title": "Grout", "cost": {"material": 4}}, ctx())
    assert (await estimates.get("estimate", estimate, OWNER)).aggregate["total"] == 34.0
    await estimates.call_verb(
        "estimate",
        estimate,
        "mark_not_needed",
        ctx(AGENT, base_version=3),
        collection="line_items",
        item_id=a,
        args={"reason": "owner supplies tile"},
    )
    read = await estimates.get("estimate", estimate, OWNER)
    assert read.aggregate["total"] == 4.0
    assert (await estimates.view("estimate", estimate, "totals", OWNER)).value == {
        "total": 4.0,
        "status_not_needed": 30.0,
        "status_ordinary": 4.0,
    }


async def test_approve_is_human_only_and_records_the_caller(estimates, estimate):
    a = (
        (
            await estimates.create_item(
                "estimate", estimate, "line_items", {"title": "Tile", "cost": {"material": 10}}, ctx()
            )
        )
        .changed[0]
        .id
    )
    with pytest.raises(FieldNotWritableError):
        await estimates.call_verb(
            "estimate", estimate, "approve", ctx(AGENT, base_version=2), collection="line_items", item_id=a
        )
    await estimates.call_verb(
        "estimate", estimate, "approve", ctx(EDITOR, base_version=2), collection="line_items", item_id=a
    )
    item = (await estimates.get_item("estimate", estimate, "line_items", a, OWNER)).item
    assert item["approved_by"] == "u-editor"


async def test_an_approved_item_must_have_a_price(estimates, estimate):
    a = (await estimates.create_item("estimate", estimate, "line_items", {"title": "Free"}, ctx())).changed[0].id
    with pytest.raises(GuardFailedError) as err:
        await estimates.call_verb(
            "estimate", estimate, "approve", ctx(EDITOR, base_version=2), collection="line_items", item_id=a
        )
    assert err.value.guard == "approved_items_have_a_price"
