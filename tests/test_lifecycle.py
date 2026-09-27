"""Lifecycles, transitions, state validators and verbs that set fields together (R6, R6b)."""

from __future__ import annotations

import pytest

from domain_state.errors import TransitionNotAllowedError, ValidationFailedError
from domain_state.ops import TransitionOp
from tests.conftest import AGENT, EDITOR, OWNER, ctx


async def _line_item(service, estimate):
    result = await service.create_item("estimate", estimate, "line_items", {"title": "Tile"}, ctx())
    return result.changed[0].id, result.version


async def test_named_transition_moves_state(estimates, estimate):
    item_id, v = await _line_item(estimates, estimate)
    await estimates.transition(
        "estimate", estimate, "defer", ctx(base_version=v), collection="line_items", item_id=item_id
    )
    item = (await estimates.get_item("estimate", estimate, "line_items", item_id, OWNER)).item
    assert item["status"] == "undecided"


async def test_transition_from_the_wrong_state_is_refused(estimates, estimate):
    item_id, v = await _line_item(estimates, estimate)
    with pytest.raises(TransitionNotAllowedError) as err:
        await estimates.transition(
            "estimate", estimate, "unlock", ctx(base_version=v), collection="line_items", item_id=item_id
        )
    assert "defer" in err.value.hint


async def test_unknown_transition_is_refused(estimates, estimate):
    item_id, v = await _line_item(estimates, estimate)
    with pytest.raises(TransitionNotAllowedError):
        await estimates.transition(
            "estimate", estimate, "explode", ctx(base_version=v), collection="line_items", item_id=item_id
        )


async def test_transition_roles_are_enforced(estimates, estimate):
    item_id, v = await _line_item(estimates, estimate)
    with pytest.raises(TransitionNotAllowedError):
        await estimates.transition(
            "estimate", estimate, "lock", ctx(AGENT, base_version=v), collection="line_items", item_id=item_id
        )
    await estimates.transition(
        "estimate", estimate, "lock", ctx(EDITOR, base_version=v), collection="line_items", item_id=item_id
    )


async def test_state_validator_refuses_an_invalid_combination(estimates, estimate):
    item_id, v = await _line_item(estimates, estimate)
    with pytest.raises(ValidationFailedError):
        await estimates.transition(
            "estimate", estimate, "drop", ctx(base_version=v), collection="line_items", item_id=item_id
        )
    with pytest.raises(ValidationFailedError):
        await estimates.update_item(
            "estimate", estimate, "line_items", item_id, {"not_needed_reason": "x"}, ctx(base_version=v)
        )


async def test_verb_sets_status_and_reason_together(estimates, estimate):
    item_id, v = await _line_item(estimates, estimate)
    result = await estimates.call_verb(
        "estimate",
        estimate,
        "mark_not_needed",
        ctx(AGENT, base_version=v),
        collection="line_items",
        item_id=item_id,
        args={"reason": "client has one"},
    )
    item = next(c.item for c in result.changed if c.id == item_id)
    assert item["status"] == "not_needed" and item["not_needed_reason"] == "client has one"
    frames = await estimates.history("estimate", estimate, OWNER, item_id=item_id)
    assert frames[-1].type == "item_transitioned" and frames[-1].verb == "mark_not_needed"
    await estimates.call_verb(
        "estimate", estimate, "restore", ctx(AGENT, base_version=v + 1), collection="line_items", item_id=item_id
    )
    item = (await estimates.get_item("estimate", estimate, "line_items", item_id, OWNER)).item
    assert item["status"] == "ordinary" and item["not_needed_reason"] is None


async def test_verb_args_are_validated(estimates, estimate):
    item_id, v = await _line_item(estimates, estimate)
    with pytest.raises(ValidationFailedError):
        await estimates.call_verb(
            "estimate",
            estimate,
            "mark_not_needed",
            ctx(base_version=v),
            collection="line_items",
            item_id=item_id,
            args={"reason": ""},
        )


async def test_aggregate_lifecycle_and_root_transition(research, project):
    await research.transition("project", project, "submit", ctx(AGENT, base_version=1))
    with pytest.raises(TransitionNotAllowedError):
        await research.transition("project", project, "publish", ctx(AGENT, base_version=2))
    await research.apply(
        "project",
        project,
        [TransitionOp(name="publish", fields={"published_by": "u-owner"})],
        ctx(OWNER, base_version=2),
    )
    read = await research.get("project", project, OWNER)
    assert read.aggregate["status"] == "published" and read.aggregate["published_by"] == "u-owner"
