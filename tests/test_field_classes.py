"""Field classes are enforced on every write path, verbs included (R9, D11)."""

from __future__ import annotations

import pytest

from domain_state.errors import FieldNotWritableError
from domain_state.ops import TransitionOp, UpdateItem
from tests.conftest import AGENT, EDITOR, OWNER, ctx


async def _line_item(service, estimate, **data):
    result = await service.create_item("estimate", estimate, "line_items", {"title": "Tile", **data}, ctx())
    return result.changed[0].id, result.version


async def test_agent_writing_a_guarded_field_is_refused_and_nothing_changes(estimates, estimate):
    item_id, v = await _line_item(estimates, estimate)
    before = await estimates.get("estimate", estimate, OWNER)
    with pytest.raises(FieldNotWritableError) as err:
        await estimates.update_item(
            "estimate",
            estimate,
            "line_items",
            item_id,
            {"approved_by": "agent-emma", "notes": "x"},
            ctx(AGENT, base_version=v),
        )
    assert err.value.field == "approved_by"
    assert await estimates.get("estimate", estimate, OWNER) == before


async def test_guarded_field_is_writable_by_its_roles(estimates, estimate):
    item_id, v = await _line_item(estimates, estimate, cost={"material": 1})
    await estimates.update_item(
        "estimate", estimate, "line_items", item_id, {"approved_by": "u-editor"}, ctx(EDITOR, base_version=v)
    )
    item = (await estimates.get_item("estimate", estimate, "line_items", item_id, OWNER)).item
    assert item["approved_by"] == "u-editor"


async def test_resending_an_unchanged_guarded_value_is_not_a_write(estimates, estimate):
    item_id, v = await _line_item(estimates, estimate)
    await estimates.update_item(
        "estimate", estimate, "line_items", item_id, {"approved_by": None, "notes": "n"}, ctx(AGENT, base_version=v)
    )


async def test_guarded_field_on_create_is_refused_for_other_roles(estimates, estimate):
    with pytest.raises(FieldNotWritableError):
        await estimates.create_item("estimate", estimate, "line_items", {"title": "T", "approved_by": "x"}, ctx(AGENT))


@pytest.mark.parametrize(
    ("field", "value", "hint_word"),
    [
        ("total", 5, "server"),
        ("status", "locked", "transition"),
        ("verdict", "dismissed", "set_verdict"),
        ("position", "a", "move"),
        ("parent_id", "x", "reparent"),
        ("id", "x", "server-minted"),
    ],
)
async def test_derived_system_and_lifecycle_fields_cannot_be_patched(estimates, estimate, field, value, hint_word):
    item_id, v = await _line_item(estimates, estimate)
    with pytest.raises(FieldNotWritableError) as err:
        await estimates.update_item("estimate", estimate, "line_items", item_id, {field: value}, ctx(base_version=v))
    assert err.value.field == field
    assert hint_word in err.value.hint


async def test_immutable_field_is_set_on_create_and_frozen_after(research, project):
    s = (await research.create_item("project", project, "sections", {"title": "s"}, ctx())).changed[0].id
    created = await research.create_item(
        "project", project, "notes", {"title": "n", "origin": "import"}, ctx(), parent_id=s
    )
    assert created.changed[0].item["origin"] == "import"
    with pytest.raises(FieldNotWritableError):
        await research.update_item(
            "project", project, "notes", created.changed[0].id, {"origin": "x"}, ctx(base_version=created.version)
        )


async def test_transition_fields_pass_the_same_checks(estimates, estimate):
    item_id, v = await _line_item(estimates, estimate)
    op = TransitionOp(name="defer", collection="line_items", item_id=item_id, fields={"approved_by": "me"})
    with pytest.raises(FieldNotWritableError):
        await estimates.apply("estimate", estimate, [op], ctx(AGENT, base_version=v))


async def test_a_verb_cannot_write_a_field_its_callers_role_may_not(research, project):
    s = (await research.create_item("project", project, "sections", {"title": "s"}, ctx())).changed[0].id
    with pytest.raises(FieldNotWritableError) as err:
        await research.call_verb(
            "project", project, "sneaky_lock", ctx(AGENT, base_version=2), collection="sections", item_id=s
        )
    assert err.value.field == "locked_by"
    await research.call_verb(
        "project", project, "sneaky_lock", ctx(OWNER, base_version=2), collection="sections", item_id=s
    )


async def test_an_elevated_verb_writes_guarded_fields_but_only_for_its_roles(research, project):
    s = (await research.create_item("project", project, "sections", {"title": "s"}, ctx())).changed[0].id
    with pytest.raises(FieldNotWritableError):
        await research.call_verb(
            "project", project, "lock_section", ctx(AGENT, base_version=2), collection="sections", item_id=s
        )
    await research.call_verb(
        "project", project, "lock_section", ctx(EDITOR, base_version=2), collection="sections", item_id=s
    )
    item = (await research.get_item("project", project, "sections", s, OWNER)).item
    assert item["locked_by"] == "u-editor"


async def test_root_guarded_field_enforced_in_batches_too(research, project):
    ops = [UpdateItem(collection="sections", item_id="x", patch={})]  # never reached
    with pytest.raises(FieldNotWritableError):
        await research.apply(
            "project",
            project,
            [{"op": "update_root", "patch": {"published_by": "agent-emma"}}, *ops],
            ctx(AGENT, base_version=1),
        )
