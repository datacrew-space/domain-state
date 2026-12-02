"""Run records and transcript items for agent turns, and the verbs that write them (contract sections 4 and 5).

Both collections are written only by the runner's system principal: an agent must not edit, finish or forge its
own run, or the conversation it will be shown next time.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from agent_kit.port import TranscriptEntry
from domain_state.definition import AggregateType
from domain_state.errors import GuardFailedError
from domain_state.fields import derived, immutable
from domain_state.model import Item, Lifecycle, Transition
from domain_state.standard_items import RunRecord
from domain_state.types import ActorKind, Concurrency

TURN_KIND = "turn"
SYSTEM_VERBS = frozenset({"start_turn_run", "bind_turn_lock", "append_transcript"})
"""Root verbs only the runner may call. A tool surface never offers them (nor any write to the collections of
`TurnRun` and `TranscriptItem` items)."""
_END = ("finished_at", "duration_ms", "error_code", "conversation_ref")


class TurnRun(RunRecord):
    """One agent turn. Created already running; ends `completed` or `failed`."""

    lifecycle = Lifecycle(
        initial="queued",
        transitions=[
            Transition("start", to="running", from_states=["queued"], sets=["started_at"]),
            Transition("complete", to="completed", from_states=["running"], sets=_END),
            Transition("fail", to="failed", from_states=["queued", "running"], sets=_END),
        ],
    )

    agent: str = immutable("")
    """The plugin's `name`."""
    started_by: str = immutable("")
    """`actor_id` of the person whose turn it is."""
    conversation_ref: str | None = derived(None)
    """What the agent returned in `Done`; None while running and on failure."""
    lock_digest: str | None = None
    """SHA-256 (hex) of the lock token this run holds. A credential is honoured only while the lock's holder
    hashes to this. The token itself is never stored."""


class StartTurnRunArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent: str = Field(min_length=1)
    started_by: str = Field(min_length=1)


class BindTurnLockArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    lock_digest: str = Field(min_length=64, max_length=64, pattern="^[0-9a-f]{64}$")


class FinishTurnRunArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["completed", "failed"]
    error_code: str | None = None
    conversation_ref: str | None = None


def _system_only(principal) -> None:
    if principal.actor_kind is not ActorKind.system:
        raise GuardFailedError("only the turn runner may write this collection")


def register_turn_runs(at: AggregateType, *, collection: str = "runs") -> None:
    """Add `start_turn_run` (root: creates the record and starts it in one commit) and `finish_turn_run` (on a
    record) to `at`, plus the guard that keeps the collection system-written. `collection` holds `TurnRun`s."""
    if not issubclass(at.item_class(collection), TurnRun):
        raise TypeError(f"{collection} does not hold TurnRun items")

    @at.verb("start_turn_run", args=StartTurnRunArgs, concurrency=Concurrency.commutative)
    def start_turn_run(draft, args: StartTurnRunArgs) -> None:
        """Record a turn as running. The new record is in `changed`; its id is the run id."""
        run_id = draft.create(
            collection,
            {"kind": TURN_KIND, "agent": args.agent, "started_by": args.started_by, "queued_at": draft.now},
        )
        draft.transition("start", fields={"started_at": draft.now}, collection=collection, item_id=run_id)

    @at.verb("bind_turn_lock", collection=collection, args=BindTurnLockArgs, concurrency=Concurrency.commutative)
    def bind_turn_lock(draft, args: BindTurnLockArgs) -> None:
        """Tie a running turn to the lock it holds (the digest of its token), so its credential is honoured only
        while that same lock holder is current. Written once, right after `start_turn_run`."""
        run: TurnRun = draft.target
        if run.status != "running" or run.lock_digest is not None:
            raise GuardFailedError("only a running turn that is not yet bound can be bound to its lock")
        draft.update({"lock_digest": args.lock_digest})

    @at.verb("finish_turn_run", collection=collection, args=FinishTurnRunArgs, concurrency=Concurrency.commutative)
    def finish_turn_run(draft, args: FinishTurnRunArgs) -> None:
        """End a running turn as completed or failed, computing its timings."""
        run: TurnRun = draft.target
        end: datetime = draft.now
        start = run.started_at or run.queued_at or end
        fields = {
            "finished_at": end,
            "duration_ms": max(0, round((end - start).total_seconds() * 1000)),
            "error_code": args.error_code,
            "conversation_ref": args.conversation_ref,
        }
        draft.transition("complete" if args.status == "completed" else "fail", fields=fields)

    @at.guard("turn_runs_are_system_written", applies_to=collection)
    def turn_runs_are_system_written(ctx, before, after) -> None:
        _system_only(ctx.principal)


class TranscriptItem(Item):
    """One user or assistant message of a stateless agent's conversation. Append-only."""

    title_field = "role"

    conversation_ref: str = immutable()
    run_id: str = immutable()
    role: Literal["user", "assistant"] = immutable()
    text: str = immutable()


class AppendTranscriptArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    conversation_ref: str = Field(min_length=1)
    run_id: str = Field(min_length=1)
    entries: list[TranscriptEntry] = Field(min_length=1)


def register_transcript(at: AggregateType, *, collection: str = "transcript") -> None:
    """Add `append_transcript` (root) and a system-only guard for `collection`, which holds `TranscriptItem`s."""
    if not issubclass(at.item_class(collection), TranscriptItem):
        raise TypeError(f"{collection} does not hold TranscriptItem items")

    @at.verb("append_transcript", args=AppendTranscriptArgs, concurrency=Concurrency.commutative)
    def append_transcript(draft, args: AppendTranscriptArgs) -> None:
        """Append messages to a conversation, in order."""
        for entry in args.entries:
            draft.create(
                collection,
                {
                    "conversation_ref": args.conversation_ref,
                    "run_id": args.run_id,
                    "role": entry.role,
                    "text": entry.text,
                },
            )

    @at.guard("transcript_is_system_written", applies_to=collection)
    def transcript_is_system_written(ctx, before, after) -> None:
        _system_only(ctx.principal)
