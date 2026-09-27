"""Strict vs commutative concurrency, 428/409 and CAS races (R15, R16, D2)."""

from __future__ import annotations

import pytest

from domain_state.errors import VersionConflictError, VersionRequiredError
from domain_state.model import Verdict
from tests.conftest import AGENT, EDITOR, OWNER, ctx


async def _two_items(service, estimate):
    a = (await service.create_item("estimate", estimate, "line_items", {"title": "A"}, ctx())).changed[0].id
    b = (await service.create_item("estimate", estimate, "line_items", {"title": "B"}, ctx())).changed[0].id
    return a, b  # aggregate now at version 3


async def test_strict_op_without_base_version_is_version_required(estimates, estimate):
    a, _ = await _two_items(estimates, estimate)
    with pytest.raises(VersionRequiredError) as err:
        await estimates.update_item("estimate", estimate, "line_items", a, {"notes": "x"}, ctx())
    assert err.value.current_version == 3


async def test_two_writers_same_base_version_one_wins_other_gets_touched_items(estimates, estimate):
    a, _ = await _two_items(estimates, estimate)
    await estimates.update_item("estimate", estimate, "line_items", a, {"notes": "first"}, ctx(EDITOR, base_version=3))
    with pytest.raises(VersionConflictError) as err:
        await estimates.update_item(
            "estimate", estimate, "line_items", a, {"notes": "second"}, ctx(AGENT, base_version=3)
        )
    conflict = err.value
    assert conflict.current_version == 4
    assert conflict.touched_items_changed is True
    [current] = conflict.current_items
    assert current["id"] == a and current["item"]["notes"] == "first"
    item = (await estimates.get_item("estimate", estimate, "line_items", a, OWNER)).item
    assert item["notes"] == "first"


async def test_conflict_says_when_touched_items_did_not_change(estimates, estimate):
    a, b = await _two_items(estimates, estimate)
    await estimates.update_item("estimate", estimate, "line_items", b, {"notes": "other"}, ctx(base_version=3))
    with pytest.raises(VersionConflictError) as err:
        await estimates.update_item("estimate", estimate, "line_items", a, {"notes": "mine"}, ctx(base_version=3))
    assert err.value.touched_items_changed is False
    assert "retry" in err.value.hint


async def test_touched_items_changed_is_conservative_when_frames_are_compacted(estimates, estimate, store):
    a, b = await _two_items(estimates, estimate)
    await estimates.update_item("estimate", estimate, "line_items", b, {"notes": "other"}, ctx(base_version=3))
    store.compact(estimate, through_version=4)
    with pytest.raises(VersionConflictError) as err:
        await estimates.update_item("estimate", estimate, "line_items", a, {"notes": "mine"}, ctx(base_version=3))
    assert err.value.touched_items_changed is True


async def test_commutative_op_with_stale_version_succeeds_with_a_warning(estimates, estimate):
    a, _ = await _two_items(estimates, estimate)
    result = await estimates.create_item("estimate", estimate, "line_items", {"title": "C"}, ctx(base_version=1))
    assert result.version == 4
    assert result.warnings
    result = await estimates.set_verdict("estimate", estimate, "line_items", a, Verdict.dismissed, ctx(base_version=1))
    assert result.version == 5


async def test_commutative_op_is_reapplied_when_it_loses_the_cas_race(estimates, estimate, store):
    a, _ = await _two_items(estimates, estimate)

    async def other_writer():
        await estimates.update_item("estimate", estimate, "line_items", a, {"notes": "racer"}, ctx(base_version=3))

    store.run_before_next_commit(other_writer)
    result = await estimates.create_item("estimate", estimate, "line_items", {"title": "C"}, ctx(AGENT))
    assert result.version == 5
    read = await estimates.get("estimate", estimate, OWNER)
    assert [i["title"] for i in read.aggregate["line_items"]] == ["A", "B", "C"]
    assert read.aggregate["line_items"][0]["notes"] == "racer"


async def test_strict_op_that_loses_the_cas_race_is_a_conflict(estimates, estimate, store):
    a, _ = await _two_items(estimates, estimate)

    async def other_writer():
        await estimates.update_item("estimate", estimate, "line_items", a, {"notes": "racer"}, ctx(base_version=3))

    store.run_before_next_commit(other_writer)
    with pytest.raises(VersionConflictError) as err:
        await estimates.update_item("estimate", estimate, "line_items", a, {"notes": "mine"}, ctx(base_version=3))
    assert err.value.current_items[0]["item"]["notes"] == "racer"


async def test_commutative_retries_are_bounded(estimates, estimate, store):
    await _two_items(estimates, estimate)
    for n in range(5):

        async def racer(n=n):
            await estimates.create_item("estimate", estimate, "line_items", {"title": f"r{n}"}, ctx())

        store.run_before_next_commit(racer)
    with pytest.raises(VersionConflictError):
        await estimates.create_item("estimate", estimate, "line_items", {"title": "C"}, ctx())


async def test_a_batch_is_strict_if_any_member_is(estimates, estimate):
    a, _ = await _two_items(estimates, estimate)
    ops = [
        {"op": "create", "collection": "line_items", "data": {"title": "C"}},
        {"op": "update", "collection": "line_items", "item_id": a, "patch": {"notes": "x"}},
    ]
    with pytest.raises(VersionRequiredError):
        await estimates.apply("estimate", estimate, ops, ctx())
    only_creates = ops[:1]
    await estimates.apply("estimate", estimate, only_creates, ctx())


async def test_declared_verb_concurrency_is_used(research, project):
    s = (await research.create_item("project", project, "sections", {"title": "s"}, ctx())).changed[0].id
    result = await research.call_verb(
        "project", project, "add_note", ctx(base_version=1), args={"section_id": s, "title": "n"}
    )
    assert result.version == 3
    with pytest.raises(VersionRequiredError):
        await research.call_verb("project", project, "sneaky_lock", ctx(), collection="sections", item_id=s)
