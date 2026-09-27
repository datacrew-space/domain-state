"""Frames as the append-only log and change feed (R18, R20, R21, D7), and regenerable flags (R28b, D12)."""

from __future__ import annotations

import pytest

from domain_state.errors import ValidationFailedError
from domain_state.frames import Delta, FullView, reduce_frames
from domain_state.model import Verdict
from tests.conftest import AGENT, OWNER, ctx


async def test_every_frame_names_the_actor_from_the_principal(estimates, estimate):
    await estimates.create_item("estimate", estimate, "line_items", {"title": "T"}, ctx(AGENT, reason="from quote"))
    frame = (await estimates.history("estimate", estimate, OWNER))[-1]
    assert frame.actor.actor_id == "agent-emma"
    assert frame.actor.actor_kind == "agent" and frame.actor.role == "agent:author"
    assert frame.actor.agent_run_id == "run-1"
    assert frame.ai_assisted is True
    assert frame.reason == "from quote"


async def test_forged_actor_fields_in_a_request_are_rejected(estimates, estimate):
    with pytest.raises(ValidationFailedError):
        await estimates.create_item(
            "estimate", estimate, "line_items", {"title": "T", "actor_id": "u-owner"}, ctx(AGENT)
        )
    with pytest.raises(ValidationFailedError):
        await estimates.apply(
            "estimate",
            estimate,
            [{"op": "create", "collection": "line_items", "data": {"title": "T"}, "actor_kind": "human"}],
            ctx(AGENT),
        )


async def test_frames_carry_before_and_after_snapshots(estimates, estimate):
    item_id = (await estimates.create_item("estimate", estimate, "line_items", {"title": "T"}, ctx())).changed[0].id
    await estimates.update_item("estimate", estimate, "line_items", item_id, {"title": "U"}, ctx(base_version=2))
    frames = await estimates.history("estimate", estimate, OWNER, item_id=item_id)
    assert [f.type for f in frames] == ["item_created", "item_updated"]
    assert frames[0].before is None and frames[0].after["title"] == "T"
    assert frames[1].before["title"] == "T" and frames[1].after["title"] == "U"
    assert frames[1].version == 3 and frames[1].seq == 0


async def test_derived_root_change_is_logged_so_frames_fold_to_the_full_read(estimates, estimate):
    await estimates.update_root("estimate", estimate, {"tax_rate": 0.5}, ctx(base_version=1))
    result = await estimates.create_item(
        "estimate", estimate, "line_items", {"title": "T", "cost": {"material": 10}}, ctx()
    )
    assert [f.type for f in (await estimates.history("estimate", estimate, OWNER)) if f.version == 3] == [
        "item_created",
        "root_updated",
    ]
    assert any(c.collection is None and c.item["total"] == 15.0 for c in result.changed)


async def test_reduce_frames_equals_the_full_read(research, project):
    s = (await research.create_item("project", project, "sections", {"title": "s1"}, ctx())).changed[0].id
    await research.create_item("project", project, "sections", {"title": "s2"}, ctx())
    await research.move("project", project, "sections", s, ctx(base_version=3), after_id=None)
    await research.set_verdict("project", project, "sections", s, Verdict.dismissed, ctx())
    await research.update_root("project", project, {"summary": {"headline": "h"}}, ctx(base_version=5))
    await research.transition("project", project, "submit", ctx(base_version=6))
    history = await research.history("project", project, OWNER)
    read = await research.get("project", project, OWNER)
    assert reduce_frames(history) == read.aggregate
    assert history[-1].version == read.version


async def test_changes_returns_a_delta_that_folds_onto_the_older_state(research, project):
    await research.create_item("project", project, "sections", {"title": "s1"}, ctx())
    at_v2 = (await research.get("project", project, OWNER)).aggregate
    await research.create_item("project", project, "sections", {"title": "s2"}, ctx())
    await research.update_root("project", project, {"title": "new"}, ctx(base_version=3))
    changes = await research.changes("project", project, 2, AGENT)
    assert isinstance(changes, Delta)
    assert changes.version == 4 and [f.version for f in changes.frames] == [3, 4]
    assert reduce_frames(changes.frames, at_v2) == (await research.get("project", project, OWNER)).aggregate
    assert (await research.changes("project", project, 4, AGENT)).frames == []


async def test_changes_answers_a_full_view_when_compacted(research, project, store):
    await research.create_item("project", project, "sections", {"title": "s1"}, ctx())
    store.compact(project, through_version=2)
    changes = await research.changes("project", project, 1, AGENT)
    assert isinstance(changes, FullView) and changes.reason == "compacted"
    assert changes.aggregate == (await research.get("project", project, OWNER)).aggregate
    assert isinstance(await research.changes("project", project, 2, AGENT), Delta)


async def test_changes_answers_a_full_view_when_a_delete_is_in_range(research, project):
    s = (await research.create_item("project", project, "sections", {"title": "s1"}, ctx())).changed[0].id
    await research.delete_item("project", project, "sections", s, ctx(base_version=2))
    changes = await research.changes("project", project, 1, AGENT)
    assert isinstance(changes, FullView) and changes.reason == "deleted_in_range"


async def test_changes_rejects_a_future_version(research, project):
    with pytest.raises(ValidationFailedError):
        await research.changes("project", project, 9, AGENT)


async def test_dependents_are_flagged_regenerable_in_the_same_commit(research, project):
    s = (await research.create_item("project", project, "sections", {"title": "s1"}, ctx())).changed[0].id
    f = (
        (await research.create_item("project", project, "findings", {"title": "f", "derived_from": [s]}, ctx()))
        .changed[0]
        .id
    )
    result = await research.update_item("project", project, "sections", s, {"body": "new"}, ctx(base_version=3))
    finding = next(c.item for c in result.changed if c.id == f)
    assert finding["regenerable"] is True and s in finding["regenerable_reason"]
    frames = [fr for fr in await research.history("project", project, OWNER) if fr.version == 4]
    assert [fr.type for fr in frames] == ["item_updated", "item_updated"]
    # a regenerating run re-declares its sources, which clears the flag
    await research.update_item(
        "project", project, "findings", f, {"summary": "redone", "derived_from": [s]}, ctx(base_version=4)
    )
    assert (await research.get_item("project", project, "findings", f, OWNER)).item["regenerable"] is False


async def test_dismissing_or_deleting_a_source_flags_dependents(research, project):
    s = (await research.create_item("project", project, "sections", {"title": "s1"}, ctx())).changed[0].id
    f = (
        (await research.create_item("project", project, "findings", {"title": "f", "derived_from": [s]}, ctx()))
        .changed[0]
        .id
    )
    await research.set_verdict("project", project, "sections", s, Verdict.dismissed, ctx())
    assert (await research.get_item("project", project, "findings", f, OWNER)).item["regenerable"] is True
    await research.update_item("project", project, "findings", f, {"derived_from": [s]}, ctx(base_version=4))
    await research.delete_item("project", project, "sections", s, ctx(base_version=5))
    assert (await research.get_item("project", project, "findings", f, OWNER)).item["regenerable"] is True


async def test_derived_from_must_point_at_existing_items(research, project):
    from domain_state.errors import RefBrokenError

    with pytest.raises(RefBrokenError):
        await research.create_item("project", project, "findings", {"title": "f", "derived_from": ["ghost"]}, ctx())
