"""R4b: each ref declares what happens when its target is archived or deleted (restrict | keep | nullify),
and cross-aggregate refs `{type, aggregate_id, item_id}` are validated through an optional RefResolver."""

from __future__ import annotations

import pytest
from pydantic import Field

from domain_state.definition import Domain
from domain_state.errors import RefBrokenError
from domain_state.fields import open_field
from domain_state.model import Aggregate, Item, Verdict
from domain_state.ports import AllowAllAuthorizer
from domain_state.refs import ItemRef, ServiceRefResolver
from domain_state.service import DomainService
from domain_state.stores.memory import InMemoryStore
from tests.conftest import OWNER, ctx

domain = Domain("plans", roles=["owner", "editor"])


class Phase(Item):
    title: str


class Task(Item):
    title: str
    phase_id: str | None = open_field(None, ref="phases", on_archive="restrict")
    tag_id: str | None = open_field(None, ref="phases", on_archive="nullify", on_delete="nullify")
    see_also: str | None = open_field(None, ref="phases", on_delete="keep")
    comment_on: ItemRef | None = None


class Plan(Aggregate):
    title: str
    parent_plan: ItemRef | None = None
    phases: list[Phase] = Field(default_factory=list)
    tasks: list[Task] = Field(default_factory=list)


plans = domain.aggregate(Plan, name="plan")


@pytest.fixture
def service(clock) -> DomainService:
    return DomainService(domain, InMemoryStore(), AllowAllAuthorizer(), clock=clock)


async def _setup(service, **task_fields):
    plan = (await service.create("plan", {"title": "P"}, ctx())).aggregate_id
    phase = (await service.create_item("plan", plan, "phases", {"title": "ph"}, ctx())).changed[0].id
    fields = {k: phase for k in task_fields}
    task = (await service.create_item("plan", plan, "tasks", {"title": "t", **fields}, ctx())).changed[0].id
    return plan, phase, task


async def _task(service, plan, task):
    return (await service.get_item("plan", plan, "tasks", task, OWNER)).item


async def test_restrict_refuses_to_archive_a_referenced_target(service):
    plan, phase, task = await _setup(service, phase_id=True)
    with pytest.raises(RefBrokenError) as err:
        await service.set_verdict("plan", plan, "phases", phase, Verdict.dismissed, ctx())
    assert task in err.value.message
    assert (await service.get_item("plan", plan, "phases", phase, OWNER)).item["verdict"] == "kept"


async def test_restrict_ignores_referrers_that_are_themselves_archived(service):
    plan, phase, task = await _setup(service, phase_id=True)
    await service.set_verdict("plan", plan, "tasks", task, Verdict.dismissed, ctx())
    await service.set_verdict("plan", plan, "phases", phase, Verdict.dismissed, ctx())


async def test_nullify_on_archive_clears_the_ref_and_logs_it(service):
    plan, phase, task = await _setup(service, tag_id=True)
    result = await service.set_verdict("plan", plan, "phases", phase, Verdict.dismissed, ctx())
    assert (await _task(service, plan, task))["tag_id"] is None
    assert {c.id for c in result.changed} == {phase, task}
    frames = await service.history("plan", plan, OWNER, item_id=task)
    assert frames[-1].type == "item_updated" and frames[-1].before["tag_id"] == phase


async def test_keep_on_archive_leaves_the_ref_dangling(service):
    plan, phase, task = await _setup(service, see_also=True)
    await service.set_verdict("plan", plan, "phases", phase, Verdict.dismissed, ctx())
    assert (await _task(service, plan, task))["see_also"] == phase


async def test_delete_policies_restrict_nullify_and_keep(service):
    plan, phase, task = await _setup(service, phase_id=True)
    with pytest.raises(RefBrokenError):
        await service.delete_item("plan", plan, "phases", phase, ctx(base_version=3))

    plan, phase, task = await _setup(service, tag_id=True)
    await service.delete_item("plan", plan, "phases", phase, ctx(base_version=3))
    assert (await _task(service, plan, task))["tag_id"] is None

    plan, phase, task = await _setup(service, see_also=True)
    await service.delete_item("plan", plan, "phases", phase, ctx(base_version=3))
    assert (await _task(service, plan, task))["see_also"] == phase


def test_nullify_needs_a_nullable_field():
    bad = Domain("bad", roles=["owner"])

    class A(Item):
        title: str

    class B(Item):
        a_id: str = open_field(ref="as_", on_archive="nullify")

    class Agg(Aggregate):
        as_: list[A] = Field(default_factory=list)
        bs: list[B] = Field(default_factory=list)

    with pytest.raises(ValueError, match="nullify"):
        bad.aggregate(Agg, name="agg")


async def test_cross_aggregate_refs_are_not_checked_without_a_resolver(service):
    plan = (await service.create("plan", {"title": "P"}, ctx())).aggregate_id
    ref = {"type": "plan", "aggregate_id": "nowhere", "item_id": "nothing"}
    await service.create_item("plan", plan, "tasks", {"title": "t", "comment_on": ref}, ctx())


async def test_cross_aggregate_refs_are_validated_through_the_resolver(clock):
    service = DomainService(domain, InMemoryStore(), AllowAllAuthorizer(), clock=clock)
    service.ref_resolver = ServiceRefResolver([service])
    other = (await service.create("plan", {"title": "Other"}, ctx())).aggregate_id
    phase = (await service.create_item("plan", other, "phases", {"title": "ph"}, ctx())).changed[0].id
    plan = await service.create("plan", {"title": "P", "parent_plan": {"type": "plan", "aggregate_id": other}}, ctx())
    plan_id = plan.aggregate_id

    good = {"type": "plan", "aggregate_id": other, "item_id": phase}
    await service.create_item("plan", plan_id, "tasks", {"title": "ok", "comment_on": good}, ctx())
    for bad in (
        {"type": "plan", "aggregate_id": other, "item_id": "missing"},
        {"type": "plan", "aggregate_id": "missing"},
        {"type": "unknown_type", "aggregate_id": other},
    ):
        with pytest.raises(RefBrokenError) as err:
            await service.create_item("plan", plan_id, "tasks", {"title": "bad", "comment_on": bad}, ctx())
        assert err.value.field == "comment_on"
    with pytest.raises(RefBrokenError):
        await service.update_root(
            "plan", plan_id, {"parent_plan": {"type": "plan", "aggregate_id": "gone"}}, ctx(base_version=2)
        )
