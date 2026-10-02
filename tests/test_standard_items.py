"""Standard item kinds: run records (R6c) and decision requests (R6e), with their state validators (R6b)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from pydantic import Field, ValidationError

from domain_state.definition import Domain
from domain_state.errors import (
    FieldNotWritableError,
    GuardFailedError,
    TransitionNotAllowedError,
    ValidationFailedError,
)
from domain_state.fields import immutable
from domain_state.model import Aggregate
from domain_state.ports import AllowAllAuthorizer
from domain_state.service import DomainService
from domain_state.standard_items import (
    DecisionRequest,
    EnqueueRunArgs,
    RequestDecisionArgs,
    RunRecord,
    register_decision_requests,
    register_run_records,
)
from domain_state.stores.memory import InMemoryStore
from domain_state.types import ActorKind, Principal
from tests.conftest import AGENT, OWNER, ctx

ORCHESTRATOR = Principal(actor_id="trigger", actor_kind=ActorKind.system, role="orchestrator")

domain = Domain("pipeline", roles=["owner", "agent:author", "orchestrator"])


class Pipeline(Aggregate):
    title: str
    runs: list[RunRecord] = Field(default_factory=list)
    decisions: list[DecisionRequest] = Field(default_factory=list)


pipelines = domain.aggregate(Pipeline, name="pipeline")
register_run_records(pipelines)
register_decision_requests(pipelines)


@pytest.fixture
def service(clock) -> DomainService:
    return DomainService(domain, InMemoryStore(), AllowAllAuthorizer(), clock=clock)


@pytest.fixture
async def pipeline(service) -> str:
    return (await service.create("pipeline", {"title": "Hunt"}, ctx())).aggregate_id


async def _item(service, pipeline, collection, item_id):
    return (await service.get_item("pipeline", pipeline, collection, item_id, OWNER)).item


async def _verb(service, pipeline, name, principal=ORCHESTRATOR, item_id=None, collection=None, **args):
    return await service.call_verb(
        "pipeline", pipeline, name, ctx(principal), collection=collection, item_id=item_id, args=args
    )


# --- run records ------------------------------------------------------------------------------------


async def _run(service, pipeline, **args):
    result = await _verb(service, pipeline, "enqueue_run", kind="gather", steering_ids=["s1"], **args)
    return result.changed[0].id


async def test_a_run_moves_queued_running_completed_with_server_timings(service, pipeline, clock):
    run = await _run(service, pipeline)
    assert (await _item(service, pipeline, "runs", run))["status"] == "queued"
    clock.advance(seconds=1)
    await _verb(service, pipeline, "start_run", item_id=run)
    clock.advance(seconds=2.5)
    await _verb(service, pipeline, "finish_run", item_id=run, status="completed")
    record = await _item(service, pipeline, "runs", run)
    assert record["status"] == "completed" and record["duration_ms"] == 2500
    assert record["steering_ids"] == ["s1"] and record["finished_at"]


async def test_a_failed_run_records_its_error_code(service, pipeline):
    run = await _run(service, pipeline)
    await _verb(service, pipeline, "start_run", item_id=run)
    await _verb(service, pipeline, "finish_run", item_id=run, status="failed", error_code="upstream_timeout")
    assert (await _item(service, pipeline, "runs", run))["error_code"] == "upstream_timeout"


async def test_the_orchestrator_may_report_its_own_timings(service, pipeline):
    run = await _run(service, pipeline)
    started = datetime(2026, 9, 26, 11, 0, tzinfo=UTC)
    await _verb(service, pipeline, "start_run", item_id=run, at=started.isoformat())
    await _verb(service, pipeline, "finish_run", item_id=run, status="degraded", at="2026-09-26T11:00:03+00:00")
    assert (await _item(service, pipeline, "runs", run))["duration_ms"] == 3000


async def test_a_queued_run_can_be_cancelled(service, pipeline):
    run = await _run(service, pipeline)
    await _verb(service, pipeline, "cancel_run", item_id=run)
    record = await _item(service, pipeline, "runs", run)
    assert record["status"] == "cancelled" and record["duration_ms"] == 0


async def test_a_rerun_is_a_new_record_and_the_old_one_never_changes(service, pipeline):
    run = await _run(service, pipeline)
    await _verb(service, pipeline, "start_run", item_id=run)
    await _verb(service, pipeline, "finish_run", item_id=run, status="failed", error_code="boom")
    before = await _item(service, pipeline, "runs", run)
    with pytest.raises(TransitionNotAllowedError):
        await _verb(service, pipeline, "start_run", item_id=run)
    result = await _verb(service, pipeline, "rerun_run", item_id=run)
    rerun = next(c for c in result.changed if c.id != run).item
    assert rerun["rerun_of"] == run and rerun["status"] == "queued" and rerun["kind"] == "gather"
    assert await _item(service, pipeline, "runs", run) == before


async def test_run_record_fields_are_not_editable(service, pipeline):
    run = await _run(service, pipeline)
    version = (await service.get("pipeline", pipeline, OWNER)).version
    for patch in ({"finished_at": "2026-01-01T00:00:00Z"}, {"kind": "other"}, {"error_code": "x"}):
        with pytest.raises(FieldNotWritableError):
            await service.update_item("pipeline", pipeline, "runs", run, patch, ctx(base_version=version))


def test_a_terminal_run_needs_finished_at_and_duration():
    with pytest.raises(ValidationError):
        RunRecord(kind="k", status="completed")
    with pytest.raises(ValidationError):
        RunRecord(kind="k", status="queued", finished_at=datetime.now(UTC), duration_ms=1)
    RunRecord(kind="k", status="failed", finished_at=datetime.now(UTC), duration_ms=0)


# --- decision requests ------------------------------------------------------------------------------


async def _decision(service, pipeline, **overrides):
    args = {"question": "Use source A?", "recommended_answer": "yes", "options": ["yes", "no"], "blocking": True}
    result = await _verb(service, pipeline, "request_decision", AGENT, **{**args, **overrides})
    return result.changed[0].id


async def test_answers_record_who_answered_from_the_credential(service, pipeline):
    by_agent = await _decision(service, pipeline)
    await _verb(service, pipeline, "answer_decision", AGENT, item_id=by_agent, choice="no", reasoning="stale")
    answer = (await _item(service, pipeline, "decisions", by_agent))["answer"]
    assert answer["answered_by"] == "agent" and answer["actor"] == AGENT.actor_id and answer["choice"] == "no"

    by_human = await _decision(service, pipeline)
    await _verb(service, pipeline, "answer_decision", OWNER, item_id=by_human, text="go ahead")
    item = await _item(service, pipeline, "decisions", by_human)
    assert item["status"] == "answered" and item["answer"]["answered_by"] == "operator"


async def test_a_choice_must_be_one_of_the_options(service, pipeline):
    decision = await _decision(service, pipeline)
    with pytest.raises(ValidationFailedError):
        await _verb(service, pipeline, "answer_decision", OWNER, item_id=decision, choice="maybe")


async def test_only_the_system_may_time_a_request_out_to_its_recommendation(service, pipeline):
    decision = await _decision(service, pipeline)
    with pytest.raises(FieldNotWritableError):
        await _verb(service, pipeline, "time_out_decision", AGENT, item_id=decision)
    await _verb(service, pipeline, "time_out_decision", ORCHESTRATOR, item_id=decision)
    answer = (await _item(service, pipeline, "decisions", decision))["answer"]
    assert answer["answered_by"] == "timeout" and answer["choice"] == "yes"


async def test_a_forged_timeout_through_a_raw_transition_is_refused(service, pipeline):
    decision = await _decision(service, pipeline)
    version = (await service.get("pipeline", pipeline, OWNER)).version
    forged = {"answer": {"choice": "yes", "answered_by": "timeout", "actor": AGENT.actor_id}}
    with pytest.raises(GuardFailedError) as err:
        await service.transition(
            "pipeline",
            pipeline,
            "answer",
            ctx(AGENT, base_version=version),
            collection="decisions",
            item_id=decision,
            fields=forged,
        )
    assert err.value.guard == "truthful_answer"


async def test_a_request_can_be_cancelled_and_then_not_answered(service, pipeline):
    decision = await _decision(service, pipeline)
    await _verb(service, pipeline, "cancel_decision", OWNER, item_id=decision, reason="moot")
    assert (await _item(service, pipeline, "decisions", decision))["status"] == "cancelled"
    with pytest.raises(TransitionNotAllowedError):
        await _verb(service, pipeline, "answer_decision", OWNER, item_id=decision, text="late")


def test_answered_iff_there_is_an_answer():
    with pytest.raises(ValidationError):
        DecisionRequest(question="q", status="answered")
    with pytest.raises(ValidationError):
        DecisionRequest(question="q", answer={"text": "t", "answered_by": "operator", "actor": "u"})


# --- subclass-field hook ----------------------------------------------------------------------------


class StageRun(RunRecord):
    stage: str = immutable()
    checkpoint_kind: str = immutable()


class StageEnqueueArgs(EnqueueRunArgs):
    stage: str
    checkpoint_kind: str


class ScopedDecision(DecisionRequest):
    stage: str = immutable()


class ScopedRequestArgs(RequestDecisionArgs):
    stage: str


class StagePipeline(Aggregate):
    title: str
    runs: list[StageRun] = Field(default_factory=list)
    decisions: list[ScopedDecision] = Field(default_factory=list)


stage_pipelines = domain.aggregate(StagePipeline, name="stage_pipeline")
register_run_records(stage_pipelines, enqueue_args=StageEnqueueArgs)
register_decision_requests(stage_pipelines, request_args=ScopedRequestArgs)


async def _stage_pipeline(service) -> str:
    return (await service.create("stage_pipeline", {"title": "Hunt"}, ctx())).aggregate_id


async def _sverb(service, pid, name, principal=ORCHESTRATOR, item_id=None, collection=None, **args):
    return await service.call_verb(
        "stage_pipeline", pid, name, ctx(principal), collection=collection, item_id=item_id, args=args
    )


async def test_enqueue_run_stores_the_subclass_fields_and_rerun_copies_them(service):
    pid = await _stage_pipeline(service)
    result = await _sverb(service, pid, "enqueue_run", kind="gather", stage="search", checkpoint_kind="query")
    run = result.changed[0].id
    item = (await service.get_item("stage_pipeline", pid, "runs", run, OWNER)).item
    assert item["stage"] == "search" and item["checkpoint_kind"] == "query" and item["status"] == "queued"
    await _sverb(service, pid, "finish_run", item_id=run, collection="runs", status="failed")
    again = await _sverb(service, pid, "rerun_run", item_id=run, collection="runs")
    copy = (await service.get_item("stage_pipeline", pid, "runs", again.changed[0].id, OWNER)).item
    assert copy["stage"] == "search" and copy["checkpoint_kind"] == "query" and copy["rerun_of"] == run


async def test_enqueue_run_still_requires_the_subclass_fields(service):
    pid = await _stage_pipeline(service)
    with pytest.raises(ValidationFailedError):
        await _sverb(service, pid, "enqueue_run", kind="gather")


async def test_truthful_answer_still_applies_to_a_subclass_with_required_fields(service):
    pid = await _stage_pipeline(service)
    asked = await _sverb(service, pid, "request_decision", question="go?", stage="search")
    decision = asked.changed[0].id
    item = (await service.get_item("stage_pipeline", pid, "decisions", decision, OWNER)).item
    assert item["stage"] == "search"
    version = (await service.get("stage_pipeline", pid, OWNER)).version
    forged = {"answer": {"text": "yes", "answered_by": "operator", "actor": "someone-else"}}
    with pytest.raises(GuardFailedError) as err:
        await service.transition(
            "stage_pipeline",
            pid,
            "answer",
            ctx(OWNER, base_version=version),
            collection="decisions",
            item_id=decision,
            fields=forged,
        )
    assert err.value.guard == "truthful_answer"
    await _sverb(service, pid, "answer_decision", OWNER, item_id=decision, collection="decisions", text="yes")
    done = (await service.get_item("stage_pipeline", pid, "decisions", decision, OWNER)).item
    assert done["answer"]["actor"] == OWNER.actor_id


def test_registration_rejects_a_subclass_whose_required_fields_the_args_do_not_cover():
    bad = domain.aggregate(StagePipeline, name="stage_pipeline_bad")
    with pytest.raises(TypeError, match="stage"):
        register_run_records(bad)
    with pytest.raises(TypeError, match="stage"):
        register_decision_requests(bad)


def test_registration_rejects_args_that_are_not_a_subclass_or_add_unknown_fields():
    class Unknown(EnqueueRunArgs):
        nope: str

    at = domain.aggregate(Pipeline, name="pipeline_unknown")
    with pytest.raises(TypeError, match="nope"):
        register_run_records(at, enqueue_args=Unknown)
