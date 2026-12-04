"""The turn runner: lock, run record, heartbeat, deadlines, relay (contract section 4).

One `TurnRunner` serves one agent. `start` returns as soon as the turn is running; the turn itself lives in a
background task owned by the runner, so a client that disconnects does not end it.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import uuid
from collections.abc import AsyncIterator, Awaitable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Literal, Protocol, Self, TypeVar
from urllib.parse import quote

from pydantic import SecretStr

from agent_kit.port import (
    Agent,
    AgentErrorCode,
    AgentPortError,
    AggregateRef,
    CredentialRefusedError,
    DelegatedTokenSource,
    Done,
    ErrorEvent,
    InlineTools,
    RefusalReason,
    RemoteTools,
    ReplyDelta,
    ToolAccess,
    ToolCall,
    ToolDefinition,
    ToolResult,
    TranscriptEntry,
    TurnClaims,
    TurnCredential,
    TurnCredentials,
    TurnInput,
    render_input,
)
from agent_kit.turns.events import TurnEnded, TurnEnvelope, TurnEvent, TurnStarted
from agent_kit.turns.locks import RenewableTurnLock
from domain_state.errors import (
    DependencyUnavailableError,
    DomainError,
    IdempotencyMismatchError,
    NotFoundError,
    TransitionNotAllowedError,
    TurnInProgressError,
)
from domain_state.ops import OpContext
from domain_state.service import DomainService
from domain_state.turns import Turn
from domain_state.types import ActorKind, Principal

logger = logging.getLogger(__name__)


def _digest(token: str) -> str:
    """What a run record keeps of its lock token: the token itself never leaves the process that holds it."""
    return hashlib.sha256(token.encode()).hexdigest()


_T = TypeVar("_T")

EndWrite = Literal["recorded", "already_ended", "unrecorded"]
"""How writing a run's end went: done, found already ended (by a reclaim elsewhere), or the store failed."""

STALLED = "turn_stalled"
LOCK_LOST = "turn_lock_lost"
START_FAILED = "turn_start_failed"
TRANSCRIPT_FAILED = "transcript_write_failed"
END_UNRECORDED = "turn_end_unrecorded"
AGENT_FAILED = "agent_failed"


def remote_endpoint(base: str, aggregate: AggregateRef) -> str:
    """The MCP URL a remote harness is handed for one turn: the surface's `endpoint` plus the aggregate the credential is
    bound to, `{endpoint}/{type}/{id}`. The credential port verifies a credential against an aggregate, so the URL
    names it, as every HTTP route does in its path."""
    return f"{base.rstrip('/')}/{quote(aggregate.type, safe='')}/{quote(aggregate.id, safe='')}"


class TurnConfigError(Exception):
    """The runner was wired up wrongly. Raised at construction or at `start`, never mid-turn."""


class TranscriptNotConfiguredError(TurnConfigError):
    """A stateless agent needs `TurnConfig.transcript_collection`."""


class TurnAbandonedError(Exception):
    """The runner was closed before the turn ended. The run record stays `running` until it is reclaimed."""


@dataclass(frozen=True)
class TurnConfig:
    heartbeat_limit: timedelta = timedelta(seconds=120)
    """Longest silence (no agent event, no tool activity) before the turn is failed as stalled. It is also the
    lock's lifetime between renewals, so a crashed process stops blocking the aggregate this long after its last
    sign of life."""
    tool_deadline: timedelta = timedelta(seconds=60)
    close_deadline: timedelta = timedelta(seconds=10)
    store_deadline: timedelta = timedelta(seconds=10)
    """Longest any one call to the lock or the store may take (acquire, renew, release, reading the aggregate,
    writing a run record or the transcript). A call that outlasts it is treated as failed, so a hung backend
    ends the turn instead of hanging it."""
    subscriber_queue: int = 1000
    """Events a `subscribe()` consumer may fall behind by before it is dropped."""
    credential_ttl: timedelta = timedelta(minutes=30)
    runs_collection: str = "runs"
    transcript_collection: str | None = None


class ToolSurface(Protocol):
    """The tool layer, as the runner sees it."""

    endpoint: str | None
    """The app's MCP base URL, for remote agents. None when the app serves no endpoint. A remote turn is handed
    `{endpoint}/{aggregate_type}/{aggregate_id}` (`remote_endpoint`)."""

    def definitions(self, role: str) -> Sequence[ToolDefinition]: ...

    async def execute(self, claims: TurnClaims, call: ToolCall) -> ToolResult:
        """Run one tool call as `claims.principal()`. `claims` come from `TurnRunner.authenticate`: the signature,
        expiry, aggregate and the run's liveness are already checked, so an implementation has nothing to
        verify. Never raises for a refused or failed call."""
        ...


class _End:
    """The agent's stream ended."""


class _Lost:
    """A lock renewal failed."""


@dataclass
class _Crash:
    error: BaseException


_END = _End()
_LOST = _Lost()
_STREAM_END = object()


class TurnStream:
    """The events of one turn, from `turn_started` to `turn_ended`."""

    def __init__(self, run_id: str, *, replayed: bool = False) -> None:
        self.run_id = run_id
        self.replayed = replayed
        """True when this is the answer to a repeated `start` with the same `op_id`: the original run, which is
        not run again. It holds only `turn_ended`, with the original outcome."""
        self._queue: asyncio.Queue[Any] = asyncio.Queue()
        self._finished = asyncio.Event()
        self._result: TurnEnded | None = None

    def _push(self, event: TurnEvent) -> None:
        self._queue.put_nowait(event)
        if isinstance(event, TurnEnded):
            self._result = event
            self._queue.put_nowait(_STREAM_END)
            self._finished.set()

    def _abandon(self) -> None:
        if not self._finished.is_set():
            self._queue.put_nowait(_STREAM_END)
            self._finished.set()

    def __aiter__(self) -> AsyncIterator[TurnEvent]:
        return self

    async def __anext__(self) -> TurnEvent:
        item = await self._queue.get()
        if item is _STREAM_END:
            self._queue.put_nowait(_STREAM_END)
            raise StopAsyncIteration
        return item

    async def wait(self) -> TurnEnded:
        """Wait for the turn to end and return how it ended."""
        await self._finished.wait()
        if self._result is None:
            raise TurnAbandonedError(f"turn {self.run_id} was abandoned when the runner closed")
        return self._result


class Subscription:
    """Every turn event on one aggregate. Close it (or leave the `async with`) when done.

    The queue is bounded. A consumer that falls more than `maxsize` events behind is dropped: its backlog is
    discarded, `overflowed` is set and its iteration ends, so a stuck reader cannot grow memory. The consumer
    resynchronises the way a reconnecting client does (the stream route's `since_version` / `full`)."""

    def __init__(
        self, hub: dict[tuple[str, str], set[Subscription]], key: tuple[str, str], maxsize: int = 1000
    ) -> None:
        self._hub = hub
        self._key = key
        self._queue: asyncio.Queue[Any] = asyncio.Queue(maxsize=maxsize)
        self.overflowed = False
        hub.setdefault(key, set()).add(self)

    def _push(self, envelope: TurnEnvelope) -> None:
        if self._queue.full():
            self.overflowed = True
            logger.warning("subscriber to %s %s fell too far behind and was dropped", *self._key)
            while not self._queue.empty():
                self._queue.get_nowait()
            self.close()
            return
        self._queue.put_nowait(envelope)

    def close(self) -> None:
        subscribers = self._hub.get(self._key)
        if subscribers is not None:
            subscribers.discard(self)
            if not subscribers:
                del self._hub[self._key]
        if self._queue.full():
            self._queue.get_nowait()
        self._queue.put_nowait(_STREAM_END)

    def __aiter__(self) -> AsyncIterator[TurnEnvelope]:
        return self

    async def __anext__(self) -> TurnEnvelope:
        item = await self._queue.get()
        if item is _STREAM_END:
            self._queue.put_nowait(_STREAM_END)  # one slot was just freed by the get
            raise StopAsyncIteration
        return item

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        self.close()


@dataclass
class _Turn:
    type_name: str
    aggregate_id: str
    run_id: str
    held: Turn
    stream: TurnStream
    expires_at: datetime
    """When the turn's credential expires."""
    queue: asyncio.Queue[Any] = field(default_factory=asyncio.Queue)
    last_activity: float = 0.0
    in_flight: int = 0
    """Tool calls running now."""
    lost: bool = False
    over: bool = False
    """The turn has ended or is ending: its credential is dead and inline tool calls are refused."""


class TurnRunner:
    def __init__(
        self,
        service: DomainService,
        *,
        agent: Agent,
        credentials: TurnCredentials,
        tools: ToolSurface,
        system_principal: Principal,
        config: TurnConfig = TurnConfig(),
    ) -> None:
        if not isinstance(service.turn_lock, RenewableTurnLock):
            raise TurnConfigError("the service's turn lock must be renewable (agent_kit.turns.RenewableTurnLock)")
        if system_principal.actor_kind is not ActorKind.system:
            raise TurnConfigError("system_principal must be a system actor")
        if agent.tool_mode == "remote" and not tools.endpoint:
            raise TurnConfigError("a remote agent needs a tool surface with an endpoint")
        self.service = service
        self.agent = agent
        self.credentials = credentials
        self.tools = tools
        self.system_principal = system_principal
        self.config = config
        self._lock: RenewableTurnLock = service.turn_lock
        self._hub: dict[tuple[str, str], set[Subscription]] = {}
        self._tasks: set[asyncio.Task[None]] = set()
        self._turns: dict[str, _Turn] = {}
        """Turns running in this process, by run id. Pruned when a turn ends."""
        self._unrecorded: dict[str, datetime] = {}
        """Runs of this process that ended but whose end the store would not record, so their record still says
        `running`: run id -> when the credential expires. `authenticate` refuses them until then."""
        self._closed = False

    # --- public ---------------------------------------------------------------------------------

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
        """Take the aggregate's turn, record the run and start the agent. Raises `TurnInProgressError` while
        another turn holds the aggregate (nothing is written), and `NotFoundError` if `principal` cannot write it.

        With a `delegation` (the user's session), its token is taken first and handed to the agent in the tool
        access (`delegated_token`). A session that can no longer act raises `DelegationRefusedError` (or
        `DelegationUnavailableError`) before anything is written. The token is never recorded or emitted.

        A repeated `start` with an `op_id` that already started a run does not run the agent again: it returns a
        stream with `replayed=True` holding the original run's `turn_ended`."""
        if self._closed:
            raise TurnConfigError("the runner is closed")
        if not self.agent.stateful and self.config.transcript_collection is None:
            raise TranscriptNotConfiguredError("a stateless agent needs TurnConfig.transcript_collection")
        delegated = await delegation.token() if delegation is not None else None
        held = await self._within(self.service.begin_turn(type_name, aggregate_id, principal))
        run_id: str | None = None
        started = False
        try:
            await self._renew(held)
            await self._stall_leftovers(type_name, aggregate_id, strict=True)
            before = await self._run_records(type_name, aggregate_id)
            run_id = await self._write_start(type_name, aggregate_id, principal, op_id)
            if run_id in before:
                started = True  # not ours to fail: the run is the original one
                return await self._replayed(type_name, aggregate_id, run_id, held)
            await self._bind_lock(type_name, aggregate_id, run_id, held)
            credential = await self.credentials.mint(
                principal, AggregateRef(type=type_name, id=aggregate_id), run_id, self.config.credential_ttl
            )
            state = (await self._within(self.service.get(type_name, aggregate_id, self.system_principal))).aggregate
            ref = conversation_ref or self._latest_ref(state)
            transcript = () if self.agent.stateful else self._transcript(state, ref)
            stream = TurnStream(run_id)
            running = _Turn(type_name, aggregate_id, run_id, held, stream, credential.claims.expires_at)
            tools = self._tool_access(running, credential, AggregateRef(type=type_name, id=aggregate_id), delegated)
            self._emit(running, TurnStarted(run_id=run_id, conversation_ref=ref))
            task = asyncio.create_task(self._drive(running, principal, turn, ref, tools, transcript))
            self._tasks.add(task)
            self._turns[run_id] = running
            task.add_done_callback(self._tasks.discard)
            task.add_done_callback(lambda _: self._turns.pop(run_id, None))
            started = True
            return stream
        finally:
            if not started:
                if run_id is not None:
                    await self._finish_record(type_name, aggregate_id, run_id, "failed", START_FAILED, None)
                await self._release(held)

    async def _replayed(self, type_name: str, aggregate_id: str, run_id: str, held: Turn) -> TurnStream:
        """The answer to a repeated `start`: the original run's outcome, read from its record. The lock this
        call took is released at once, since no turn runs."""
        try:
            record = (await self._run_records(type_name, aggregate_id))[run_id]
        finally:
            await self._release(held)
        logger.info("start replayed for run %s on %s %s; the agent was not run again", run_id, type_name, aggregate_id)
        stream = TurnStream(run_id, replayed=True)
        stream._push(
            TurnEnded(
                run_id=run_id,
                status="completed" if record.get("status") == "completed" else "failed",
                error_code=record.get("error_code"),
                conversation_ref=record.get("conversation_ref"),
            )
        )
        return stream

    async def _run_records(self, type_name: str, aggregate_id: str) -> dict[str, dict[str, Any]]:
        state = (await self._within(self.service.get(type_name, aggregate_id, self.system_principal))).aggregate
        return {item["id"]: item for item in state.get(self.config.runs_collection, [])}

    async def reclaim_stalled(self, aggregates: Iterable[tuple[str, str]] = ()) -> list[str]:
        """Fail the `running` records of turns whose process died. For each `(type, id)` named, take the lock
        as the system principal: if that works the holder is gone, so its records are stalled; if the lock is
        held the turn is alive and is left alone. Returns the run ids it failed."""
        reclaimed: list[str] = []
        for type_name, aggregate_id in aggregates:
            try:
                held = await self._within(self.service.begin_turn(type_name, aggregate_id, self.system_principal))
            except TurnInProgressError:
                continue
            except NotFoundError:
                logger.warning("reclaim skipped %s %s: not found", type_name, aggregate_id)
                continue
            try:
                reclaimed += await self._stall_leftovers(type_name, aggregate_id)
            finally:
                await self._release(held)
        return reclaimed

    async def authenticate(self, credential: str | SecretStr | None, *, aggregate: AggregateRef) -> TurnClaims:
        """The one place a turn credential is checked. The credential port verifies signature, expiry and that it
        is for `aggregate`; this adds liveness: the credential is accepted only while its run record is `running`
        and the turn has not ended or lost its lock in this process. A completed, failed, stalled or abandoned
        run's credential is refused at once. Raises `CredentialRefusedError`. Every route that takes a credential
        (the HTTP and MCP auth dependency) and the inline tool executor go through here."""
        claims = await self._within(self.credentials.verify(credential, aggregate=aggregate))
        turn = self._turns.get(claims.run_id)
        if (turn is not None and (turn.over or turn.lost)) or claims.run_id in self._unrecorded:
            raise self._refuse(RefusalReason.run_ended)
        state = (await self._within(self.service.get(aggregate.type, aggregate.id, self.system_principal))).aggregate
        record = next((i for i in state.get(self.config.runs_collection, []) if i["id"] == claims.run_id), None)
        if record is None:
            raise self._refuse(RefusalReason.wrong_run)
        if record.get("status") != "running":
            raise self._refuse(RefusalReason.run_ended)
        holder = await self._within(self.service.turn_holder(aggregate.type, aggregate.id))
        digest = record.get("lock_digest")
        if holder is None or not isinstance(digest, str) or not hmac.compare_digest(_digest(holder), digest):
            # The record still says running but this run no longer holds the aggregate: nobody does (its end
            # could not be recorded, or its owner died and the lock lapsed) or a different turn does. Refused in
            # every process, with no sweep needed.
            raise self._refuse(RefusalReason.run_ended)
        return claims

    @staticmethod
    def _refuse(reason: RefusalReason) -> CredentialRefusedError:
        logger.warning("turn credential refused: %s", reason.value)
        return CredentialRefusedError(reason)

    def subscribe(self, type_name: str, aggregate_id: str) -> Subscription:
        """Every turn event on this aggregate from now on. The caller has already checked read access."""
        return Subscription(self._hub, (type_name, aggregate_id), self.config.subscriber_queue)

    async def aclose(self) -> None:
        """Stop the runner as a crash would: running turns are cancelled, their records stay `running` and the
        lock lapses, so `reclaim_stalled` (or the next `start`) fails them."""
        self._closed = True
        running_turns = list(self._turns.values())
        for running in running_turns:
            running.over = True
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for running in running_turns:
            running.stream._abandon()
        self._turns.clear()
        for subscribers in list(self._hub.values()):
            for subscriber in list(subscribers):
                subscriber.close()

    # --- the turn -------------------------------------------------------------------------------

    async def _drive(
        self,
        turn: _Turn,
        principal: Principal,
        user_input: TurnInput,
        ref: str | None,
        tools: ToolAccess,
        transcript: Sequence[TranscriptEntry],
    ) -> None:
        loop = asyncio.get_running_loop()
        turn.last_activity = loop.time()
        producer = asyncio.create_task(self._produce(turn, ref, user_input, tools, transcript))
        producer.add_done_callback(lambda task: self._producer_done(turn, task))
        status, error_code = "failed", AGENT_FAILED
        terminal: Done | ErrorEvent | None = None
        relay_error: ErrorEvent | None = None
        reply: list[str] = []
        try:
            while True:
                if turn.queue.empty():
                    remaining = turn.last_activity + self._silence_limit(turn) - loop.time()
                    try:
                        async with asyncio.timeout(max(remaining, 0)):  # wait_for can drop an item on 3.11
                            item = await turn.queue.get()
                    except TimeoutError:
                        if loop.time() < turn.last_activity + self._silence_limit(turn):
                            continue  # tool activity extended the deadline while we waited
                        error_code = STALLED
                        break
                else:
                    item = turn.queue.get_nowait()
                if isinstance(item, _Lost):
                    error_code = LOCK_LOST
                    break
                if isinstance(item, _Crash):
                    logger.error("agent %s crashed in run %s", self.agent.name, turn.run_id, exc_info=item.error)
                    relay_error = ErrorEvent(code=AgentErrorCode.agent_failed, message="the agent failed")
                    break
                if isinstance(item, _End):
                    logger.error("agent %s ended run %s without a terminal event", self.agent.name, turn.run_id)
                    relay_error = ErrorEvent(
                        code=AgentErrorCode.agent_failed, message="the agent ended without finishing"
                    )
                    break
                await self._touch(turn)
                if isinstance(item, Done):
                    status, error_code, terminal = "completed", None, item
                    break
                if isinstance(item, ErrorEvent):
                    error_code, terminal = item.code.value, item
                    break
                if isinstance(item, ReplyDelta):
                    reply.append(item.text)
                self._emit(turn, item)
        except asyncio.CancelledError:
            turn.over = True
            self._cancel_producer(producer)
            await self._wait_for_producer(producer, turn)
            raise
        turn.over = True  # from here the credential is dead, even if the producer ignores its cancellation
        self._cancel_producer(producer)  # signalled now; waited for only after the end is on record
        if turn.lost or error_code == LOCK_LOST:
            # Another holder may own the aggregate now: forward nothing of the agent's ending, keep no
            # conversation ref on the failed record and write no transcript.
            status, error_code, terminal, relay_error = "failed", LOCK_LOST, None, None
        ended_ref = terminal.conversation_ref if isinstance(terminal, Done) else None
        wrote = True
        if isinstance(terminal, Done) and not self.agent.stateful:
            wrote = await self._write_transcript(turn, principal, user_input, "".join(reply), ended_ref)
        if not wrote:
            status, error_code, ended_ref, terminal = "failed", TRANSCRIPT_FAILED, None, None
        written = await self._end_run(turn, status, error_code, ended_ref)
        if written == "already_ended":
            # Someone else (a sweep) ended this run first: report that ending, not ours.
            record = await self._read_run(turn.type_name, turn.aggregate_id, turn.run_id)
            if record is not None and (record.get("status"), record.get("error_code")) != (status, error_code):
                status = "completed" if record.get("status") == "completed" else "failed"
                error_code, ended_ref = record.get("error_code"), record.get("conversation_ref")
                terminal, relay_error = None, None
        if written == "unrecorded":
            # The turn is over but the record would not say so: another process still sees `running`. Do not
            # tell the client it completed; this process refuses the credential until it expires.
            self._remember_unrecorded(turn)
            if status == "completed":
                status, error_code, ended_ref, terminal = "failed", END_UNRECORDED, None, None
        await self._wait_for_producer(producer, turn)
        await self._release(turn.held)
        # Only now may a client that sees the end start the next turn.
        for event in (terminal, relay_error):
            if event is not None:
                self._emit(turn, event)
        logger.info("turn %s on %s %s ended %s %s", turn.run_id, turn.type_name, turn.aggregate_id, status, error_code)
        self._emit(
            turn,
            TurnEnded(run_id=turn.run_id, status=status, error_code=error_code, conversation_ref=ended_ref),
        )

    async def _produce(
        self,
        turn: _Turn,
        ref: str | None,
        user_input: TurnInput,
        tools: ToolAccess,
        transcript: Sequence[TranscriptEntry],
    ) -> None:
        try:
            async for event in self.agent.run_turn(
                conversation_ref=ref, turn=user_input, tools=tools, transcript=transcript
            ):
                turn.queue.put_nowait(event)
        except AgentPortError as err:
            turn.queue.put_nowait(ErrorEvent(code=err.code, message=str(err) or err.code.value))

    def _producer_done(self, turn: _Turn, task: asyncio.Task[None]) -> None:
        if task.cancelled():
            return
        error = task.exception()
        turn.queue.put_nowait(_END if error is None else _Crash(error))

    @staticmethod
    def _cancel_producer(producer: asyncio.Task[None]) -> None:
        if not producer.done():
            producer.cancel()

    async def _wait_for_producer(self, producer: asyncio.Task[None], turn: _Turn) -> None:
        if producer.done():
            return
        _, pending = await asyncio.wait({producer}, timeout=self.config.close_deadline.total_seconds())
        if pending:
            logger.warning("agent %s did not close within the deadline in run %s", self.agent.name, turn.run_id)

    # --- tools and heartbeat --------------------------------------------------------------------

    def _tool_access(
        self, turn: _Turn, credential: TurnCredential, aggregate: AggregateRef, delegated: SecretStr | None
    ) -> ToolAccess:
        if self.agent.tool_mode == "remote":
            endpoint = self.tools.endpoint
            if not endpoint:
                raise TurnConfigError("a remote agent needs a tool surface with an endpoint")
            return RemoteTools(
                endpoint=remote_endpoint(endpoint, aggregate), credential=credential.token, delegated_token=delegated
            )

        async def execute(call: ToolCall) -> ToolResult:
            refused = ToolResult(
                content={"error": {"code": "credential_refused", "message": "credential refused"}}, is_error=True
            )
            try:
                claims = await self.authenticate(credential.token, aggregate=aggregate)
            except CredentialRefusedError:
                return refused
            except (DomainError, TimeoutError):
                logger.exception("could not check the credential of run %s", turn.run_id)
                return ToolResult(
                    content={"error": {"code": "tool_unavailable", "message": "the tool is unavailable"}},
                    is_error=True,
                )
            return await self._run_tool(turn, claims, call)

        return InlineTools(
            definitions=self.tools.definitions(credential.claims.role), execute=execute, delegated_token=delegated
        )

    async def run_tool(self, claims: TurnClaims, call: ToolCall) -> ToolResult:
        """Run one tool call for a remote harness (the MCP endpoint), under claims `authenticate` has just verified.

        It is the inline executor's own path after authentication: the call counts as activity for the stall
        watchdog (the deadline and the lock lease are pushed out for as long as it runs), is bounded by
        `tool_deadline`, and never raises for a refused or failed call. The activity is recorded only in the process
        that owns the turn; a call that reaches another process is still run, but cannot keep the turn alive there."""
        return await self._run_tool(self._turns.get(claims.run_id), claims, call)

    async def _run_tool(self, turn: _Turn | None, claims: TurnClaims, call: ToolCall) -> ToolResult:
        if turn is None:
            return await self._run_bounded(claims, call)
        turn.in_flight += 1
        try:
            await self._touch(turn)
            if turn.lost:
                return ToolResult(
                    content={"error": {"code": "credential_refused", "message": "credential refused"}}, is_error=True
                )
            return await self._run_bounded(claims, call)
        finally:
            turn.in_flight -= 1
            await self._touch(turn)

    async def _run_bounded(self, claims: TurnClaims, call: ToolCall) -> ToolResult:
        try:
            return await asyncio.wait_for(self.tools.execute(claims, call), self.config.tool_deadline.total_seconds())
        except TimeoutError:
            logger.warning("tool %s timed out in run %s", call.name, claims.run_id)
            return ToolResult(
                content={"error": {"code": "tool_timeout", "message": "the tool call timed out"}}, is_error=True
            )

    def _silence_limit(self, turn: _Turn) -> float:
        """Seconds of silence tolerated now: `heartbeat_limit`, or while a tool call runs, the longer of that and
        `tool_deadline` (the call has its own deadline, and the lock must outlast it)."""
        limit = self.config.heartbeat_limit
        if turn.in_flight:
            limit = max(limit, self.config.tool_deadline)
        return limit.total_seconds()

    async def _touch(self, turn: _Turn) -> None:
        """Record a sign of life: push the deadline out and renew the lock."""
        turn.last_activity = asyncio.get_running_loop().time()
        if turn.lost:
            return
        try:
            renewed = await self._within(
                self._lock.renew(
                    turn.held.key,
                    turn.held.token,
                    ttl=timedelta(seconds=self._silence_limit(turn)),
                    now=self.service.clock.now(),
                )
            )
        except TimeoutError:
            logger.error("renewing the lock of run %s timed out; treating it as lost", turn.run_id)
            renewed = False
        if not renewed:
            turn.lost = True
            turn.queue.put_nowait(_LOST)

    async def _renew(self, held: Turn) -> None:
        if not await self._within(
            self._lock.renew(held.key, held.token, ttl=self.config.heartbeat_limit, now=self.service.clock.now())
        ):
            raise TurnInProgressError(f"turn lock {held.key} was lost while starting")

    # --- records --------------------------------------------------------------------------------

    async def _within(self, awaitable: Awaitable[_T]) -> _T:
        """Await a lock or store call with `store_deadline`; raises `TimeoutError` when it hangs."""
        async with asyncio.timeout(self.config.store_deadline.total_seconds()):
            return await awaitable

    async def _release(self, held: Turn) -> None:
        """Release the lock. A backend that fails or hangs is logged, never raised: the lock lapses by itself."""
        try:
            await self._within(self._lock.release(held.key, held.token))
        except TimeoutError:
            logger.error("releasing lock %s timed out; it lapses by itself", held.key)

    def _op(self, op_id: str | None = None) -> OpContext:
        return OpContext(principal=self.system_principal, op_id=op_id or uuid.uuid4().hex)

    async def _bind_lock(self, type_name: str, aggregate_id: str, run_id: str, held: Turn) -> None:
        """Tie the run to the lock it holds, by the digest of the token (never the token)."""
        await self._within(
            self.service.call_verb(
                type_name,
                aggregate_id,
                "bind_turn_lock",
                self._op(f"turn-bind:{run_id}"),
                collection=self.config.runs_collection,
                item_id=run_id,
                args={"lock_digest": _digest(held.token)},
            )
        )

    async def _write_start(self, type_name: str, aggregate_id: str, principal: Principal, op_id: str | None) -> str:
        result = await self._within(
            self.service.call_verb(
                type_name,
                aggregate_id,
                "start_turn_run",
                self._op(op_id),
                args={"agent": self.agent.name, "started_by": principal.actor_id},
            )
        )
        for changed in result.changed:
            if changed.collection == self.config.runs_collection and changed.item is not None:
                return changed.id
        raise TurnConfigError("start_turn_run did not create a run record; call register_turn_runs on the type")

    async def _finish_record(
        self,
        type_name: str,
        aggregate_id: str,
        run_id: str,
        status: str,
        error_code: str | None,
        ref: str | None,
    ) -> EndWrite:
        """End a run record. `already_ended` when it was ended elsewhere, `unrecorded` when the store failed or
        timed out; the lock is the caller's to release either way."""
        try:
            await self._within(
                self.service.call_verb(
                    type_name,
                    aggregate_id,
                    "finish_turn_run",
                    self._op(f"turn-end:{run_id}"),
                    collection=self.config.runs_collection,
                    item_id=run_id,
                    args={"status": status, "error_code": error_code, "conversation_ref": ref},
                )
            )
        except TimeoutError:
            logger.error("ending run %s timed out; it stays running until reclaimed", run_id)
            return "unrecorded"
        except TransitionNotAllowedError:
            logger.info("run %s was already ended elsewhere", run_id)
            return "already_ended"
        except IdempotencyMismatchError:
            # A sweep ends a run under the same operation id with its own outcome. If the record is ended, that
            # is what this is; anything else is a real failure.
            record = await self._read_run(type_name, aggregate_id, run_id)
            if record is not None and record.get("status") in ("completed", "failed"):
                logger.info("run %s was already ended elsewhere (as %s)", run_id, record.get("error_code"))
                return "already_ended"
            logger.exception("could not end run %s; it stays running until reclaimed", run_id)
            return "unrecorded"
        except DomainError:
            logger.exception("could not end run %s; it stays running until reclaimed", run_id)
            return "unrecorded"
        return "recorded"

    async def _read_run(self, type_name: str, aggregate_id: str, run_id: str) -> dict[str, Any] | None:
        """The run's record, or None if it cannot be read in time."""
        try:
            return (await self._run_records(type_name, aggregate_id)).get(run_id)
        except TimeoutError:
            logger.error("reading run %s timed out", run_id)
            return None
        except DomainError:
            logger.exception("could not read run %s", run_id)
            return None

    async def _end_run(self, turn: _Turn, status: str, error_code: str | None, ref: str | None) -> EndWrite:
        """Write the end of a turn's own run, retrying once (the operation id makes the retry idempotent)."""
        written = await self._finish_record(turn.type_name, turn.aggregate_id, turn.run_id, status, error_code, ref)
        if written == "unrecorded":
            written = await self._finish_record(turn.type_name, turn.aggregate_id, turn.run_id, status, error_code, ref)
        return written

    def _remember_unrecorded(self, turn: _Turn) -> None:
        now = self.service.clock.now()
        self._unrecorded = {run_id: expires for run_id, expires in self._unrecorded.items() if expires > now}
        self._unrecorded[turn.run_id] = turn.expires_at

    async def _stall_leftovers(self, type_name: str, aggregate_id: str, *, strict: bool = False) -> list[str]:
        """Fail every `running` record. Only valid while holding the aggregate's lock: then they are dead turns.
        With `strict` (a start), a record that cannot be failed raises `DependencyUnavailableError`: a new turn
        must not run over a run that still says `running`."""
        state = (await self._within(self.service.get(type_name, aggregate_id, self.system_principal))).aggregate
        stalled = []
        unrecorded = []
        for item in state.get(self.config.runs_collection, []):
            if item.get("status") != "running":
                continue
            written = await self._finish_record(type_name, aggregate_id, item["id"], "failed", STALLED, None)
            if written == "recorded":
                stalled.append(item["id"])
                logger.warning("run %s on %s %s was stalled by a dead turn", item["id"], type_name, aggregate_id)
            elif written == "unrecorded":
                unrecorded.append(item["id"])
        if strict and unrecorded:
            raise DependencyUnavailableError(
                f"run {unrecorded[0]} on {type_name} {aggregate_id} could not be marked stalled",
                hint="The store is not taking writes; retry the turn shortly.",
            )
        return stalled

    def _latest_ref(self, state: dict[str, Any]) -> str | None:
        for item in reversed(state.get(self.config.runs_collection, [])):
            if item.get("status") == "completed" and item.get("conversation_ref"):
                return item["conversation_ref"]
        return None

    def _transcript(self, state: dict[str, Any], ref: str | None) -> list[TranscriptEntry]:
        if ref is None or self.config.transcript_collection is None:
            return []
        return [
            TranscriptEntry(role=item["role"], text=item["text"])
            for item in state.get(self.config.transcript_collection, [])
            if item["conversation_ref"] == ref
        ]

    async def _write_transcript(
        self, turn: _Turn, principal: Principal, user_input: TurnInput, reply: str, ref: str | None
    ) -> bool:
        entries = [TranscriptEntry(role="user", text=render_input(user_input))]
        if reply:
            entries.append(TranscriptEntry(role="assistant", text=reply))
        try:
            await self._within(
                self.service.call_verb(
                    turn.type_name,
                    turn.aggregate_id,
                    "append_transcript",
                    self._op(f"turn-transcript:{turn.run_id}"),
                    args={
                        "conversation_ref": ref,
                        "run_id": turn.run_id,
                        "entries": [entry.model_dump() for entry in entries],
                    },
                )
            )
        except TimeoutError:
            logger.error("writing the transcript of run %s timed out", turn.run_id)
            return False
        except DomainError:
            logger.exception("could not write the transcript of run %s", turn.run_id)
            return False
        return True

    # --- relay ----------------------------------------------------------------------------------

    def _emit(self, turn: _Turn, event: TurnEvent) -> None:
        turn.stream._push(event)
        envelope = TurnEnvelope(run_id=turn.run_id, event=event)
        for subscriber in list(self._hub.get((turn.type_name, turn.aggregate_id), ())):
            subscriber._push(envelope)
