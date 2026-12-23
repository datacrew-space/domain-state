"""Records of each agent turn: one start and one end record, and one record per failed model call.

The app hands in the log to write to (`TurnLog`) and a function that says what to watch in an aggregate (`Watch`), and
wires both wrappers to the same log:

* `LoggedTurnRunner` is `TurnRunner` with `start` wrapped. It writes the start record, then waits on the returned
  `TurnStream` (`wait()` takes nothing off the stream the HTTP route reads) for `TurnEnded` and writes the end record:
  outcome, duration, tool calls, error code. The end record is written after clients have seen the turn end.
* `LoggedAgent` wraps the agent the runner is given. It sees every event the plugin yields, so it counts the tool calls
  and writes the one error record for a failed model call, naming which kind it was. It learns which turn it is in from
  `current_turn`, set by `start` before the runner creates the task that runs the agent.
  With inline tools it also wraps the executor, to note why a call was refused: the events carry only a status. The end
  record gets the count per tool and error code, never an argument or a message. A tool name is model text, so only a
  name that was offered is recorded.

What a record may carry is the log's job, not this module's. This module passes ids, counts, codes and the error
event's message, unchanged, as `detail`. A plugin writes that message to be safe (a status number, an exception class
name, a fixed phrase), but not every plugin need be as careful, so the log must scrub it. `TurnLog.failure` is handed
the exception itself and must record its type and frames, never its message.

A log that raises never fails a turn: the record is lost, and the exception's type is reported through the standard
library's logging.

An end record is a warning when the turn completed, added no watched item and left the aggregate as it was. A turn that
changed anything else (a note in reply, a new version of a document) did work, so it is not a problem.
"""

from __future__ import annotations

import asyncio
import re
import time
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Sequence
from contextlib import aclosing
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from typing import Any, Literal, Protocol

from agent_kit.port import (
    Agent,
    AgentEvent,
    AgentPortError,
    DelegatedTokenSource,
    ErrorEvent,
    InlineTools,
    ToolAccess,
    ToolCall,
    ToolExecutor,
    ToolFinished,
    ToolResult,
    ToolStarted,
    TranscriptEntry,
    TurnInput,
)

# `logger` is the turn runner's own standard-library logger, used here only to report a record the log refused.
from agent_kit.turns.runner import TurnAbandonedError, TurnRunner, TurnStream, logger
from domain_state.errors import DomainError
from domain_state.types import Principal

Level = Literal["info", "warning", "error"]


class TurnLog(Protocol):
    """Where records go. Every method is awaited and should not raise; one that does loses that record only."""

    async def emit(self, level: Level, message: str, **fields: Any) -> None: ...
    async def info(self, message: str, **fields: Any) -> None: ...
    async def warning(self, message: str, **fields: Any) -> None: ...
    async def error(self, message: str, **fields: Any) -> None: ...
    async def failure(self, message: str, error: BaseException, *, level: Level = "error", **fields: Any) -> None: ...


async def _isolated[T](work: Coroutine[Any, Any, T]) -> T | Exception:
    """Run `work` and return its result, or the exception it raised.

    This is the single place where a failure is isolated from the turn: the app's log and the reads made only for a
    record go through here. Cancellation is not a failure: cancelling the caller cancels `work` and raises here, and
    any other `BaseException` that is not an `Exception` is raised too.
    """
    [outcome] = await asyncio.gather(work, return_exceptions=True)
    if isinstance(outcome, BaseException) and not isinstance(outcome, Exception):
        raise outcome
    return outcome


class _Guarded:
    """A `TurnLog` that cannot fail its caller: a record the log raises on is dropped and reported by type only."""

    def __init__(self, inner: TurnLog) -> None:
        self._inner = inner

    async def emit(self, level: Level, message: str, **fields: Any) -> None:
        await self._write(message, lambda: self._inner.emit(level, message, **fields))

    async def info(self, message: str, **fields: Any) -> None:
        await self._write(message, lambda: self._inner.info(message, **fields))

    async def warning(self, message: str, **fields: Any) -> None:
        await self._write(message, lambda: self._inner.warning(message, **fields))

    async def error(self, message: str, **fields: Any) -> None:
        await self._write(message, lambda: self._inner.error(message, **fields))

    async def failure(self, message: str, error: BaseException, *, level: Level = "error", **fields: Any) -> None:
        await self._write(message, lambda: self._inner.failure(message, error, level=level, **fields))

    @staticmethod
    async def _write(message: str, write: Callable[[], Awaitable[None]]) -> None:
        async def attempt() -> None:
            await write()  # called in here, so a log that raises before returning its coroutine is isolated too

        outcome = await _isolated(attempt())
        if isinstance(outcome, Exception):
            logger.warning("turn record %r was not written: the log raised %s", message, type(outcome).__name__)


@dataclass(frozen=True)
class Watched:
    """What a turn is judged by: the ids of the items it may add, and the aggregate's content apart from the turn
    module's own collections (run records, transcript), which every turn changes."""

    item_ids: frozenset[str]
    content: dict[str, Any]


Watch = Callable[[dict[str, Any]], Watched]
"""From an aggregate's state to what is watched in it. May raise `ValueError` for a state it cannot read."""

EMPTY_MESSAGE = "turn ended without adding anything"


@dataclass
class TurnTrace:
    """What one turn has done so far, shared by the runner wrapper and the agent wrapper through `current_turn`."""

    started: float
    tool_calls: int = 0
    tool_errors: int = 0
    error_codes: Counter[tuple[str, str]] = field(default_factory=Counter)
    """Refused inline tool calls by (tool name, error code)."""
    reported: bool = False
    """An error record about this turn has been written, so its end record does not add a second one."""


current_turn: ContextVar[TurnTrace | None] = ContextVar("agent_current_turn", default=None)

_STATUS = re.compile(r"\b(?:answered|with) (\d{3})\b")
_TRANSPORT = re.compile(r"\((\w+)\)")
_ERROR_CODE = re.compile(r"[a-z][a-z0-9_]{0,39}")
UNKNOWN = "unknown"
MAX_ERROR_CODES = 20
"""Most (tool, code) pairs an end record lists; the calls of the rest are summed as `other`."""


def error_code_of(result: ToolResult) -> str:
    """The `error.code` of a refused call's result, when it has the shape of a code; else `unknown`."""
    content = result.content
    error = content.get("error") if isinstance(content, dict) else None
    code = error.get("code") if isinstance(error, dict) else None
    return code if isinstance(code, str) and _ERROR_CODE.fullmatch(code) else UNKNOWN


def summarize_error_codes(counts: Counter[tuple[str, str]]) -> list[str] | None:
    """One short line per (tool, code), most frequent first, or None when nothing was refused."""
    if not counts:
        return None
    ordered = sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    lines = [f"{name} {code}={count}" for (name, code), count in ordered[:MAX_ERROR_CODES]]
    rest = sum(count for _, count in ordered[MAX_ERROR_CODES:])
    if rest:
        lines.append(f"other={rest}")
    return lines


def classify_model_error(message: str) -> dict[str, Any]:
    """Which kind of failure an agent error message names. The inline plugin's messages are fixed phrases, a status number
    or an exception class name; `detail` always carries the (scrubbed) message too, so an unknown phrase is still read."""
    found: dict[str, Any] = {}
    text = message.lower()
    status = _STATUS.search(message)
    transport = _TRANSPORT.search(message)
    if transport:
        found["transport_error"] = transport.group(1)
    if status:
        found["error_kind"] = "http_status"
        found["http_status"] = int(status.group(1))
    elif "did not answer in time" in text or "timeout" in (transport.group(1).lower() if transport else ""):
        found["error_kind"] = "timeout"
    elif "could not be reached" in text:
        found["error_kind"] = "connection_failed"
    elif "went quiet" in text:
        found["error_kind"] = "stream_idle_timeout"
    elif "stream broke" in text:
        found["error_kind"] = "stream_broken"
    elif "ended before the reply was complete" in text:
        found["error_kind"] = "stream_ended_early"
    elif "cannot read" in text:
        found["error_kind"] = "stream_unreadable"
    elif "kept asking for tools" in text:
        found["error_kind"] = "tool_loop"
    else:
        found["error_kind"] = "unknown"
    return found


class LoggedAgent:
    """The wrapped agent, unchanged except that it counts tool calls and records a failed model call."""

    stateful: bool
    tool_mode: Literal["inline", "remote"]
    name: str

    def __init__(self, inner: Agent, records: TurnLog) -> None:
        self._inner = inner
        self._records = _Guarded(records)
        self.name = inner.name
        self.stateful = inner.stateful
        self.tool_mode = inner.tool_mode

    async def run_turn(
        self,
        *,
        conversation_ref: str | None,
        turn: TurnInput,
        tools: ToolAccess,
        transcript: Sequence[TranscriptEntry] = (),
    ) -> AsyncIterator[AgentEvent]:
        trace = current_turn.get() or TurnTrace(started=time.monotonic())
        refused: dict[str, str] = {}  # call id to error code, until the call's `ToolFinished`
        offered: frozenset[str] = frozenset()
        inline = isinstance(tools, InlineTools)
        if isinstance(tools, InlineTools):
            offered = frozenset(definition.name for definition in tools.definitions)
            tools = replace(tools, execute=self._noting_refusals(tools.execute, refused))
        try:
            async with aclosing(
                self._inner.run_turn(conversation_ref=conversation_ref, turn=turn, tools=tools, transcript=transcript)
            ) as events:
                async for event in events:
                    if isinstance(event, ToolStarted):
                        trace.tool_calls += 1
                    elif isinstance(event, ToolFinished) and event.status == "error":
                        trace.tool_errors += 1
                        if inline:
                            # Counted here, not in the executor: a plugin may refuse a call without running it.
                            name = event.name if event.name in offered else UNKNOWN
                            trace.error_codes[name, refused.pop(event.call_id, UNKNOWN)] += 1
                    elif isinstance(event, ErrorEvent):
                        trace.reported = True
                        await self._records.error(
                            "model call failed",
                            agent=self.name,
                            error_code=event.code.value,
                            detail=event.message,
                            **classify_model_error(event.message),
                        )
                    yield event
        except AgentPortError as err:
            # The runner turns this into an error event with the same code; it is recorded here, by type only.
            trace.reported = True
            await self._records.failure("model call failed", err, agent=self.name, error_code=err.code.value)
            raise
        except Exception as err:  # recorded by type and frames, then raised again unchanged
            trace.reported = True
            await self._records.failure("agent crashed", err, agent=self.name, error_code="agent_failed")
            raise

    def _noting_refusals(self, execute: ToolExecutor, refused: dict[str, str]) -> ToolExecutor:
        """`execute`, unchanged for the caller, noting in `refused` the error code of each refused call."""

        async def noted(call: ToolCall) -> ToolResult:
            result = await execute(call)
            try:
                if result.is_error:
                    refused[call.call_id] = error_code_of(result)
            except (AttributeError, KeyError, TypeError, ValueError) as err:  # what reading a result's shape can raise
                await self._records.failure("could not read a tool error for the turn record", err, level="warning")
            return result

        return noted


class LoggedTurnRunner(TurnRunner):
    """`TurnRunner` that writes the start and end record of each turn (see the module docstring)."""

    def __init__(
        self, *args: Any, records: TurnLog, watch: Watch, empty_message: str = EMPTY_MESSAGE, **kwargs: Any
    ) -> None:
        super().__init__(*args, **kwargs)
        self._records = _Guarded(records)
        self._watch_aggregate = watch
        self._empty_message = empty_message
        self._watchers: set[asyncio.Task[None]] = set()

    async def start(
        self,
        type_name: str,
        aggregate_id: str,
        principal: Principal,
        turn: TurnInput,
        *,
        conversation_ref: str | None = None,
        op_id: str | None = None,
        delegation: DelegatedTokenSource | None = None,
    ) -> TurnStream:
        trace = TurnTrace(started=time.monotonic())
        before = await self._snapshot(type_name, aggregate_id)
        token = current_turn.set(trace)
        try:
            stream = await super().start(
                type_name,
                aggregate_id,
                principal,
                turn,
                conversation_ref=conversation_ref,
                op_id=op_id,
                delegation=delegation,
            )
        except DomainError as err:
            if err.http_status >= 500:  # a store that cannot answer; a busy aggregate (409) is not a failure
                await self._records.error(
                    "turn could not start",
                    aggregate_id=aggregate_id,
                    user_id=principal.actor_id,
                    error_code=err.code.value,
                    http_status=err.http_status,
                )
            raise
        except TimeoutError as err:
            await self._records.failure("turn could not start in time", err, aggregate_id=aggregate_id)
            raise
        finally:
            current_turn.reset(token)
        if stream.replayed:
            return stream  # the original run, not run again: its own records were written when it ran
        await self._records.info(
            "turn started",
            aggregate_id=aggregate_id,
            user_id=principal.actor_id,
            run_id=stream.run_id,
            agent=self.agent.name,
        )
        watcher = asyncio.create_task(self._watch(stream, trace, type_name, aggregate_id, principal, before))
        self._watchers.add(watcher)
        watcher.add_done_callback(self._watchers.discard)
        return stream

    async def aclose(self) -> None:
        await super().aclose()
        if self._watchers:
            await asyncio.gather(*self._watchers, return_exceptions=True)

    async def _watch(
        self,
        stream: TurnStream,
        trace: TurnTrace,
        type_name: str,
        aggregate_id: str,
        principal: Principal,
        before: Watched | None,
    ) -> None:
        ids = {"aggregate_id": aggregate_id, "user_id": principal.actor_id, "run_id": stream.run_id}
        try:
            ended = await stream.wait()
        except TurnAbandonedError:
            await self._records.warning("turn abandoned: the server stopped while it ran", **ids)
            return
        duration_ms = round((time.monotonic() - trace.started) * 1000)
        after = await self._snapshot(type_name, aggregate_id)
        added: int | None = None
        unchanged = False
        if before is not None and after is not None:
            added = len(after.item_ids - before.item_ids)
            unchanged = after.content == before.content
        fields: dict[str, Any] = {
            **ids,
            "agent": self.agent.name,
            "outcome": ended.status,
            "duration_ms": duration_ms,
            "tool_calls": trace.tool_calls,
            "tool_errors": trace.tool_errors,
            "tool_error_codes": summarize_error_codes(trace.error_codes),
            "items_added": added,
            "error_code": ended.error_code,
        }
        if ended.status == "failed":
            # Failures the model call or the agent already reported are not reported twice; a stalled turn, a lost
            # lock or a store that would not record the end are, here.
            level: Level = "info" if trace.reported else "error"
            await self._records.emit(level, "turn ended", **fields)
        elif added == 0 and unchanged:
            await self._records.warning(
                self._empty_message,
                detail="nothing was added and the aggregate did not change",
                **fields,
            )
        else:
            await self._records.info("turn ended", **fields)

    async def _snapshot(self, type_name: str, aggregate_id: str) -> Watched | None:
        """The aggregate as the turn sees it, or None when it cannot be read (the record then says nothing about what
        the turn added). Reading for a record never fails the turn."""
        outcome = await _isolated(self._read_watched(type_name, aggregate_id))
        if isinstance(outcome, DomainError):
            if outcome.http_status >= 500:
                await self._records.failure(
                    "could not read the aggregate for the turn record", outcome, level="warning"
                )
            return None
        if isinstance(outcome, Exception):  # a store driver or a model fault; recorded by type
            await self._records.failure(
                "could not read the aggregate for the turn record",
                outcome,
                level="warning",
                aggregate_id=aggregate_id,
            )
            return None
        return outcome

    async def _read_watched(self, type_name: str, aggregate_id: str) -> Watched:
        async with asyncio.timeout(self.config.store_deadline.total_seconds()):
            state = (await self.service.get(type_name, aggregate_id, self.system_principal)).aggregate
        return self._watch_aggregate(state)
