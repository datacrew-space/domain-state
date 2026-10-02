"""Standard item kinds every domain can reuse: run records (R6c) and decision requests (R6e).

A domain declares a collection typed `list[RunRecord]` / `list[DecisionRequest]` (or a subclass) on its
aggregate, then calls `register_run_records(aggregate_type)` / `register_decision_requests(aggregate_type)` to
get the standard verbs. The models carry their state validators (R6b), so an invalid combination cannot be
stored through any path. Register each helper once per aggregate type (the verb names are fixed).
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from domain_state.definition import AggregateType
from domain_state.errors import FieldNotWritableError, GuardFailedError, ValidationFailedError
from domain_state.fields import derived, immutable
from domain_state.model import Item, Lifecycle, Transition
from domain_state.types import ActorKind, Concurrency

# --- run records (R6c) ------------------------------------------------------------------------------

RunStatus = Literal["queued", "running", "completed", "failed", "degraded", "cancelled"]
TERMINAL_RUN_STATES = frozenset({"completed", "failed", "degraded", "cancelled"})
_RUN_END = ("finished_at", "duration_ms", "error_code")


class RunRecord(Item):
    """The user-visible record of one run (a pipeline stage, an orchestrator step). Append-only: every field is
    set at enqueue or by a lifecycle transition, nothing is editable, and a terminal record never changes again.
    A rerun is a new record whose `rerun_of` names the old one. Queues, caches and workflow ids stay outside."""

    title_field = "kind"
    lifecycle = Lifecycle(
        initial="queued",
        transitions=[
            Transition("start", to="running", from_states=["queued"], sets=["started_at"]),
            Transition("complete", to="completed", from_states=["running"], sets=_RUN_END),
            Transition("fail", to="failed", from_states=["queued", "running"], sets=_RUN_END),
            Transition("degrade", to="degraded", from_states=["running"], sets=_RUN_END),
            Transition("cancel", to="cancelled", from_states=["queued", "running"], sets=_RUN_END),
        ],
    )

    kind: str = immutable()
    status: RunStatus = "queued"
    steering_ids: list[str] = immutable(default_factory=list)
    """Ids of the steering (items, instructions) the run ran under."""
    rerun_of: str | None = immutable(None)
    queued_at: datetime | None = immutable(None)
    started_at: datetime | None = derived(None)
    finished_at: datetime | None = derived(None)
    duration_ms: int | None = derived(None, ge=0)
    error_code: str | None = derived(None)

    @model_validator(mode="after")
    def _timings_match_status(self) -> RunRecord:
        terminal = self.status in TERMINAL_RUN_STATES
        if terminal and (self.finished_at is None or self.duration_ms is None):
            raise ValueError(f"a {self.status} run needs finished_at and duration_ms")
        if not terminal and (self.finished_at is not None or self.duration_ms is not None):
            raise ValueError(f"a {self.status} run has no finished_at or duration_ms yet")
        if self.status == "running" and self.started_at is None:
            raise ValueError("a running run needs started_at")
        return self


class EnqueueRunArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: str = Field(min_length=1)
    steering_ids: list[str] = Field(default_factory=list)


class StartRunArgs(BaseModel):
    """`at` is when the run really started, if the orchestrator knows; default is the server's clock."""

    model_config = ConfigDict(extra="forbid")
    at: datetime | None = None


class FinishRunArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: Literal["completed", "failed", "degraded"]
    error_code: str | None = None
    at: datetime | None = None


class CancelRunArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    error_code: str | None = None
    at: datetime | None = None


_FINISH_TRANSITION = {"completed": "complete", "failed": "fail", "degraded": "degrade"}


def _end_fields(record: RunRecord, end: datetime, error_code: str | None) -> dict[str, object]:
    start = record.started_at or record.queued_at or end
    return {
        "finished_at": end,
        "duration_ms": max(0, round((end - start).total_seconds() * 1000)),
        "error_code": error_code,
    }


def _extra_create_fields(
    at: AggregateType, collection: str, args_type: type[BaseModel], base_args: type[BaseModel], verb: str
) -> tuple[str, ...]:
    """Validate a subclass-field hook and return the names of the extra fields it adds.

    `args_type` must subclass the library's args model; each field it adds must be a field of the collection's
    item class; and every required field of the item class must be supplied by the base args, the library's own
    keys (`queued_at`) or those extras, so a mismatch fails at registration rather than on the first call."""
    if not issubclass(args_type, base_args):
        raise TypeError(f"{verb} args {args_type.__name__} must subclass {base_args.__name__}")
    item_fields = at.item_class(collection).model_fields
    extras = tuple(n for n in args_type.model_fields if n not in base_args.model_fields)
    unknown = [n for n in extras if n not in item_fields]
    if unknown:
        raise TypeError(f"{verb} args add {unknown}, which {at.item_class(collection).__name__} does not declare")
    supplied = set(base_args.model_fields) | set(extras) | {"queued_at"}
    missing = [n for n, f in item_fields.items() if f.is_required() and n not in supplied and n != "id"]
    if missing:
        raise TypeError(
            f"{at.item_class(collection).__name__} requires {missing}, which {verb} cannot supply; "
            f"pass an args subclass that declares them"
        )
    return extras


def register_run_records(
    at: AggregateType, *, collection: str = "runs", enqueue_args: type[EnqueueRunArgs] = EnqueueRunArgs
) -> None:
    """Add the run-record verbs to `at` for `collection` (which must hold `RunRecord`s): `enqueue_run` (root),
    `start_run`, `finish_run`, `cancel_run` and `rerun_run` (on a run). All are commutative: the lifecycle, not
    the aggregate version, keeps a run from being finished twice.

    A `RunRecord` subclass with extra fields registers with `enqueue_args`, a subclass of `EnqueueRunArgs` that
    declares them. The verb takes them from the call (so they are the caller's to supply and are validated like
    any create) and `rerun_run` copies them from the original. Each extra must be a field of the item class, and
    every required field of the item class must be covered, or registration raises `TypeError`."""
    if not issubclass(at.item_class(collection), RunRecord):
        raise TypeError(f"{collection} does not hold RunRecord items")
    extras = _extra_create_fields(at, collection, enqueue_args, EnqueueRunArgs, "enqueue_run")

    @at.verb("enqueue_run", args=enqueue_args, concurrency=Concurrency.commutative)
    def enqueue_run(draft, args: EnqueueRunArgs) -> None:
        """Record a run as queued. Returns the new record in `changed`."""
        fields = {n: getattr(args, n) for n in ("kind", "steering_ids", *extras)}
        draft.create(collection, {**fields, "queued_at": draft.now})

    @at.verb("start_run", collection=collection, args=StartRunArgs, concurrency=Concurrency.commutative)
    def start_run(draft, args: StartRunArgs) -> None:
        """Mark a queued run running."""
        draft.transition("start", fields={"started_at": args.at or draft.now})

    @at.verb("finish_run", collection=collection, args=FinishRunArgs, concurrency=Concurrency.commutative)
    def finish_run(draft, args: FinishRunArgs) -> None:
        """Finish a run as completed, failed or degraded; timings are computed, the error code recorded."""
        fields = _end_fields(draft.target, args.at or draft.now, args.error_code)
        draft.transition(_FINISH_TRANSITION[args.status], fields=fields)

    @at.verb("cancel_run", collection=collection, args=CancelRunArgs, concurrency=Concurrency.commutative)
    def cancel_run(draft, args: CancelRunArgs) -> None:
        """Cancel a queued or running run."""
        draft.transition("cancel", fields=_end_fields(draft.target, args.at or draft.now, args.error_code))

    @at.verb("rerun_run", collection=collection, concurrency=Concurrency.commutative)
    def rerun_run(draft, args) -> None:
        """Queue a new run of the same kind and steering; the finished original is left as it is."""
        original: RunRecord = draft.target
        if original.status not in TERMINAL_RUN_STATES:
            raise ValidationFailedError(
                f"run {original.id} is {original.status}; only a finished run can be rerun",
                item_id=original.id,
                hint="Wait for it to finish, or cancel it first.",
            )
        draft.create(
            collection,
            {
                "kind": original.kind,
                "steering_ids": original.steering_ids,
                **{n: getattr(original, n) for n in extras},
                "queued_at": draft.now,
                "rerun_of": original.id,
            },
        )


# --- decision requests (R6e) ------------------------------------------------------------------------


class DecisionAnswer(BaseModel):
    """Who answered is derived from the credential (R21): `operator` for a human (or any non-agent) principal,
    `agent` for an agent, `timeout` when the system timed a blocking request out to its recommendation."""

    model_config = ConfigDict(extra="forbid")

    choice: str | None = None
    text: str | None = None
    reasoning: str | None = None
    answered_by: Literal["operator", "agent", "timeout"]
    actor: str

    @model_validator(mode="after")
    def _says_something(self) -> DecisionAnswer:
        if self.choice is None and not self.text:
            raise ValueError("an answer has a choice or a text")
        return self


class DecisionRequest(Item):
    """A question the system needs a human (or agent) to answer. Answered iff it has an answer (R6b)."""

    title_field = "question"
    lifecycle = Lifecycle(
        initial="open",
        transitions=[
            Transition("answer", to="answered", from_states=["open"], sets=["answer"]),
            Transition("cancel", to="cancelled", from_states=["open"], sets=["cancel_reason"]),
        ],
    )

    question: str = immutable()
    recommended_answer: str | None = immutable(None)
    options: list[str] = immutable(default_factory=list)
    blocking: bool = immutable(False)
    status: Literal["open", "answered", "cancelled"] = "open"
    answer: DecisionAnswer | None = derived(None)
    cancel_reason: str | None = derived(None)

    @model_validator(mode="after")
    def _answered_iff_answer(self) -> DecisionRequest:
        if (self.status == "answered") != (self.answer is not None):
            raise ValueError("a decision request has an answer exactly when it is answered")
        return self


class RequestDecisionArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    question: str = Field(min_length=1)
    recommended_answer: str | None = None
    options: list[str] = Field(default_factory=list)
    blocking: bool = False


class AnswerDecisionArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    choice: str | None = None
    text: str | None = None
    reasoning: str | None = None


class CancelDecisionArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str | None = None


def register_decision_requests(
    at: AggregateType,
    *,
    collection: str = "decisions",
    timeout_roles: Sequence[str] = (),
    request_args: type[RequestDecisionArgs] = RequestDecisionArgs,
) -> None:
    """Add the decision-request verbs to `at` for `collection` (which must hold `DecisionRequest`s):
    `request_decision` (root), `answer_decision`, `time_out_decision`, `cancel_decision` (on a request), and
    the `truthful_answer` guard, which refuses any answer whose `answered_by`/`actor` do not match the caller,
    on every path including a raw `answer` transition. A timeout is accepted only from a `system` principal or
    one of `timeout_roles` (for an orchestrator that authenticates with a role rather than as system).

    A `DecisionRequest` subclass with extra fields registers with `request_args`, a subclass of
    `RequestDecisionArgs` that declares them; `request_decision` creates the item with them, and the same
    registration-time checks as `register_run_records(enqueue_args=...)` apply."""
    if not issubclass(at.item_class(collection), DecisionRequest):
        raise TypeError(f"{collection} does not hold DecisionRequest items")
    _extra_create_fields(at, collection, request_args, RequestDecisionArgs, "request_decision")
    timeout_role_set = frozenset(timeout_roles)

    def may_time_out(principal) -> bool:
        return principal.actor_kind is ActorKind.system or principal.role in timeout_role_set

    def answered_by(principal) -> str:
        return "agent" if principal.actor_kind is ActorKind.agent else "operator"

    @at.verb("request_decision", args=request_args, concurrency=Concurrency.commutative)
    def request_decision(draft, args: RequestDecisionArgs) -> None:
        """Open a decision request. The recommendation, if any, must be one of the options when options are given."""
        if args.options and args.recommended_answer is not None and args.recommended_answer not in args.options:
            raise ValidationFailedError("recommended_answer must be one of options", field="recommended_answer")
        draft.create(collection, args.model_dump())

    @at.verb("answer_decision", collection=collection, args=AnswerDecisionArgs, concurrency=Concurrency.commutative)
    def answer_decision(draft, args: AnswerDecisionArgs) -> None:
        """Answer an open request; who answered is taken from the caller's credential."""
        request: DecisionRequest = draft.target
        if args.choice is not None and request.options and args.choice not in request.options:
            raise ValidationFailedError(
                f"choice {args.choice!r} is not one of the options", field="choice", hint=f"Options: {request.options}"
            )
        if args.choice is None and not args.text:
            raise ValidationFailedError("send a choice or a text", field="choice")
        answer = {**args.model_dump(), "answered_by": answered_by(draft.principal), "actor": draft.principal.actor_id}
        draft.transition("answer", fields={"answer": answer})

    @at.verb("time_out_decision", collection=collection, concurrency=Concurrency.commutative)
    def time_out_decision(draft, args) -> None:
        """System only: answer an open blocking request with its recommendation, marked as a timeout."""
        if not may_time_out(draft.principal):
            raise FieldNotWritableError(
                "only the system or orchestrator may time a decision request out",
                hint="Answer it with answer_decision instead.",
            )
        request: DecisionRequest = draft.target
        if not request.blocking or request.recommended_answer is None:
            raise ValidationFailedError(
                "only a blocking request with a recommended_answer can time out", item_id=request.id
            )
        answer = {
            "choice": request.recommended_answer if request.options else None,
            "text": None if request.options else request.recommended_answer,
            "answered_by": "timeout",
            "actor": draft.principal.actor_id,
        }
        draft.transition("answer", fields={"answer": answer})

    @at.verb("cancel_decision", collection=collection, args=CancelDecisionArgs, concurrency=Concurrency.commutative)
    def cancel_decision(draft, args: CancelDecisionArgs) -> None:
        """Withdraw an open request."""
        draft.transition("cancel", fields={"cancel_reason": args.reason})

    @at.guard("truthful_answer", applies_to=collection)
    def truthful_answer(ctx, before, after) -> None:
        # An imported item (before is None) carries its historical answer as it was; see R12.
        if before is None or after is None or after.answer is None or before.answer == after.answer:
            return
        principal, answer = ctx.principal, after.answer
        if answer.actor != principal.actor_id:
            raise GuardFailedError("answer.actor must be the caller")
        if answer.answered_by == "timeout":
            if not may_time_out(principal):
                raise GuardFailedError("only the system or orchestrator may record a timeout answer")
        elif answer.answered_by != answered_by(principal):
            raise GuardFailedError(f"answered_by must be {answered_by(principal)} for this caller")
