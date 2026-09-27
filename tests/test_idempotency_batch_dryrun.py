"""op_id idempotency (R17, D8), batches with aliases (R11), dry runs (D9) and guards (R13b, D10)."""

from __future__ import annotations

import pytest

from domain_state.errors import GuardFailedError, IdempotencyMismatchError, ValidationFailedError
from domain_state.ops import CreateItem, UpdateItem
from tests.conftest import AGENT, OWNER, ctx


async def test_replayed_op_id_returns_the_stored_result_and_writes_nothing(estimates, estimate):
    c = ctx(AGENT, op_id="tool-call-1")
    first = await estimates.create_item("estimate", estimate, "line_items", {"title": "Tile"}, c)
    history_before = await estimates.history("estimate", estimate, OWNER)
    replay = await estimates.create_item("estimate", estimate, "line_items", {"title": "Tile"}, c)
    assert replay == first
    assert await estimates.history("estimate", estimate, OWNER) == history_before
    assert len((await estimates.get("estimate", estimate, OWNER)).aggregate["line_items"]) == 1


async def test_same_op_id_with_a_different_body_is_a_mismatch(estimates, estimate):
    await estimates.create_item("estimate", estimate, "line_items", {"title": "Tile"}, ctx(op_id="k"))
    with pytest.raises(IdempotencyMismatchError):
        await estimates.create_item("estimate", estimate, "line_items", {"title": "Grout"}, ctx(op_id="k"))


async def test_aggregate_creation_is_idempotent_too(estimates):
    first = await estimates.create("estimate", {"title": "K"}, ctx(op_id="create-1"))
    again = await estimates.create("estimate", {"title": "K"}, ctx(op_id="create-1"))
    assert again.aggregate_id == first.aggregate_id


async def test_op_records_expire_after_the_retention_window(estimates, estimate, clock):
    await estimates.create_item("estimate", estimate, "line_items", {"title": "Tile"}, ctx(op_id="k"))
    clock.advance(hours=25)
    await estimates.create_item("estimate", estimate, "line_items", {"title": "Tile"}, ctx(op_id="k"))
    assert len((await estimates.get("estimate", estimate, OWNER)).aggregate["line_items"]) == 2


async def test_replaying_a_whole_batch_converges_with_no_duplicates(estimates, estimate):
    ops = [CreateItem(collection="line_items", data={"title": f"t{i}"}) for i in range(3)]
    first = await estimates.apply("estimate", estimate, ops, ctx(op_id="step-1"))
    again = await estimates.apply("estimate", estimate, ops, ctx(op_id="step-1"))
    assert again == first
    assert len((await estimates.get("estimate", estimate, OWNER)).aggregate["line_items"]) == 3


async def test_batch_aliases_resolve_to_minted_ids(research, project):
    ops = [
        {"op": "create", "collection": "sections", "alias": "$s", "data": {"title": "S"}},
        {
            "op": "create",
            "collection": "notes",
            "alias": "$n",
            "parent_id": "$s",
            "data": {"title": "N", "see_also": "$s"},
        },
        {"op": "update", "collection": "notes", "item_id": "$n", "patch": {"title": "N2"}},
    ]
    result = await research.apply("project", project, ops, ctx(base_version=1))
    assert result.version == 2
    section_id, note_id = result.aliases["$s"], result.aliases["$n"]
    note = (await research.get_item("project", project, "notes", note_id, OWNER)).item
    assert note["parent_id"] == section_id and note["see_also"] == section_id and note["title"] == "N2"


async def test_unknown_alias_is_rejected(research, project):
    with pytest.raises(ValidationFailedError):
        await research.apply(
            "project", project, [UpdateItem(collection="sections", item_id="$x", patch={})], ctx(base_version=1)
        )


async def test_a_failing_batch_member_rolls_back_everything(estimates, estimate):
    ops = [
        CreateItem(collection="line_items", data={"title": "ok"}),
        CreateItem(collection="line_items", data={"nope": 1}),
    ]
    with pytest.raises(ValidationFailedError):
        await estimates.apply("estimate", estimate, ops, ctx())
    read = await estimates.get("estimate", estimate, OWNER)
    assert read.version == 1 and read.aggregate["line_items"] == []


async def test_empty_batch_is_rejected(estimates, estimate):
    with pytest.raises(ValidationFailedError):
        await estimates.apply("estimate", estimate, [], ctx())


async def test_dry_run_runs_every_check_and_commits_nothing(estimates, estimate):
    result = await estimates.create_item("estimate", estimate, "line_items", {"title": "T"}, ctx(dry_run=True))
    assert result.dry_run is True and result.version == 1
    assert result.changed[0].item["title"] == "T"
    read = await estimates.get("estimate", estimate, OWNER)
    assert read.version == 1 and read.aggregate["line_items"] == []
    assert len(await estimates.history("estimate", estimate, OWNER)) == 1
    with pytest.raises(ValidationFailedError):
        await estimates.create_item("estimate", estimate, "line_items", {}, ctx(dry_run=True))


async def test_item_guard_refuses_with_its_name(research, project):
    with pytest.raises(GuardFailedError) as err:
        await research.create_item("project", project, "sections", {"title": "s", "body": "a SECRET"}, ctx())
    assert err.value.guard == "no_secrets"
    assert (await research.get("project", project, OWNER)).version == 1


async def test_aggregate_guard_sees_the_whole_proposed_state(research, project):
    ops = [CreateItem(collection="sections", data={"title": f"s{i}"}) for i in range(4)]
    with pytest.raises(GuardFailedError) as err:
        await research.apply("project", project, ops, ctx())
    assert err.value.guard == "at_most_three_sections"


async def test_guards_run_on_dry_runs(research, project):
    with pytest.raises(GuardFailedError):
        await research.create_item("project", project, "sections", {"title": "s", "body": "SECRET"}, ctx(dry_run=True))
