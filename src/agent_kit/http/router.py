"""The turn routes: start a turn, and one server-sent-event stream per aggregate (contract section 6).

`POST /{path}/{id}/turns` starts a turn and answers 202 with the run id. `GET /{path}/{id}/turns/events` is the
stream: the agent's events and the aggregate's state frames, in order. State frames come from the core's change
feed (`DomainService.changes`), polled while the stream is open, so a client that reconnects resumes from the
version it last saw.

This module deliberately does not use `from __future__ import annotations`: route handlers are closures whose
annotations FastAPI must resolve (the same rule as `domain_state.fastapi.router`).
"""

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Callable
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from agent_kit.port import DelegationSessions, DelegationUnavailableError, TurnAction, TurnInput
from agent_kit.turns import TurnEnded, TurnRunner, TurnStarted
from domain_state.definition import AggregateType, Domain
from domain_state.errors import DependencyUnavailableError, DomainError, ValidationFailedError
from domain_state.fastapi.errors import ERROR_RESPONSES_READ, ERROR_RESPONSES_WRITE
from domain_state.fastapi.openapi import EXTENSION, operation_id
from domain_state.frames import Delta, FullView
from domain_state.types import Principal

logger = logging.getLogger(__name__)

TURNS = "turns"
"""The path segment the turn routes use; an aggregate may not have a collection or a verb of this name."""
SINCE_VERSION = "since_version"
LAST_EVENT_ID = "Last-Event-ID"


class StartTurnRequest(BaseModel):
    """What starts a turn: text, typed actions, or both. `op_id` (or an `Idempotency-Key` header) is required."""

    model_config = ConfigDict(extra="forbid")

    op_id: str | None = Field(default=None, min_length=1, description="Retry key; reuse it only to retry this start.")
    base_version: int | None = Field(
        default=None,
        ge=0,
        description="Accepted so every mutation takes the same envelope, and ignored: the turn lock, not a version, "
        "keeps two turns off one aggregate.",
    )
    text: str | None = Field(default=None, min_length=1)
    actions: list[TurnAction] = Field(default_factory=list)
    conversation_ref: str | None = Field(
        default=None, min_length=1, description="Continue this conversation; by default the latest one."
    )


class TurnStartedResponse(BaseModel):
    """The run the turn was recorded as. Watch it on the aggregate's event stream, or read its record."""

    run_id: str
    aggregate_id: str
    conversation_ref: str | None
    started_at: datetime | None


def sse(event: str, data: Any, event_id: int | None = None) -> str:
    """One server-sent event, as text. `data` is one line of JSON."""
    head = f"event: {event}\n" + (f"id: {event_id}\n" if event_id is not None else "")
    return f"{head}data: {json.dumps(data, separators=(',', ':'), default=str)}\n\n"


def _since(request: Request, query: int | str | None) -> int | None:
    """The version to resume from: `since_version` if given, else `Last-Event-ID`. None for a fresh connection."""
    raw, source = (query, SINCE_VERSION) if query is not None else (request.headers.get(LAST_EVENT_ID), LAST_EVENT_ID)
    if raw is None or raw == "":
        return None
    try:
        return int(raw)
    except ValueError:
        raise ValidationFailedError(
            f"{source} must be a version number",
            field=SINCE_VERSION,
            hint="Send the id of the last state frame you received, or leave it out to start from now.",
        ) from None


def build_agent_router(
    domain: Domain,
    runner: TurnRunner,
    principal_dependency: Callable[..., Any],
    *,
    keepalive: float = 15.0,
    poll_interval: float = 1.0,
    delegations: DelegationSessions | None = None,
) -> APIRouter:
    """The turn routes for every aggregate type of `domain`, behind `principal_dependency`.

    With `delegations`, a turn is started for the caller's session: the token of `delegations.session_for(<the
    caller's actor_id>)` goes to the agent, and a caller with no usable session is refused (401
    `delegation_refused`, with its reason) after the check that it may see the aggregate. Pair it with
    `install_delegation_handler` on the app. Without it a turn carries no delegated token.

    `keepalive` is the idle seconds after which a stream sends a `keepalive` event; `poll_interval` is how often
    it looks for new state frames while idle. Raises `ValueError` if an aggregate has a collection or a root verb
    named `turns`, or if an operation id would repeat."""
    if keepalive <= 0 or poll_interval <= 0:
        raise ValueError("keepalive and poll_interval must be positive")
    router = APIRouter()
    ids: list[str] = []
    for at in domain.types.values():
        _check_free(at)
        _start_route(router, domain, runner, principal_dependency, at, ids, delegations)
        _stream_route(router, domain, runner, principal_dependency, at, ids, keepalive, poll_interval)
    if len(set(ids)) != len(ids):
        raise ValueError(f"duplicate operation ids among the turn routes: {sorted(ids)}")
    return router


def _check_free(at: AggregateType) -> None:
    if TURNS in at.collections or any(v.name == TURNS and v.collection is None for v in at.verbs.values()):
        raise ValueError(f"{at.name} has a collection or verb named {TURNS!r}, which the turn routes use; rename it")


def _start_route(
    router: APIRouter,
    domain: Domain,
    runner: TurnRunner,
    principal_dependency: Callable[..., Any],
    at: AggregateType,
    ids: list[str],
    delegations: DelegationSessions | None,
) -> None:
    principal_t = Annotated[Principal, Depends(principal_dependency)]
    name = at.name
    op = operation_id(domain, "start_turn", name)
    ids.append(op)

    async def start_turn(
        aggregate_id: str,
        body: StartTurnRequest,
        principal: principal_t,
        idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
    ) -> TurnStartedResponse:
        op_id = body.op_id
        if idempotency_key:
            if op_id is not None and op_id != idempotency_key:
                raise ValidationFailedError(
                    "op_id in the body and the Idempotency-Key header differ",
                    field="op_id",
                    hint="Send one op_id, or the same value in both places.",
                )
            op_id = idempotency_key
        if not op_id:
            raise ValidationFailedError(
                "op_id is required to start a turn",
                field="op_id",
                hint="Send op_id in the body or an Idempotency-Key header: a new UUID per user action. Reuse it "
                "only to retry the same start.",
            )
        try:
            # Who may see the aggregate is decided first, so a caller that may not gets a 404 whatever it sent.
            await _within(runner, runner.service.outline(name, aggregate_id, principal))
            try:
                turn = TurnInput(text=body.text, actions=body.actions)  # one definition of "a turn needs something"
            except ValueError as err:
                raise ValidationFailedError(
                    "a turn needs text, actions, or both", field="text", hint="Send text, actions, or both."
                ) from err
            try:
                session = delegations.session_for(principal.actor_id) if delegations is not None else None
                stream = await runner.start(
                    name,
                    aggregate_id,
                    principal,
                    turn,
                    conversation_ref=body.conversation_ref,
                    op_id=op_id,
                    delegation=session,
                )
            except DelegationUnavailableError as err:
                raise DependencyUnavailableError("the user's delegated token could not be checked in time") from err
            first = await anext(stream, None)
            record = await _run_record(runner, name, aggregate_id, stream.run_id)
        except TimeoutError as err:
            raise DependencyUnavailableError("the turn could not be started in time") from err
        ref = first.conversation_ref if isinstance(first, TurnStarted | TurnEnded) else None
        return TurnStartedResponse(
            run_id=stream.run_id,
            aggregate_id=aggregate_id,
            conversation_ref=ref,
            started_at=(record or {}).get("started_at"),
        )

    router.add_api_route(
        f"/{at.path}/{{aggregate_id}}/{TURNS}",
        start_turn,
        methods=["POST"],
        operation_id=op,
        summary=f"Start an agent turn on the {name}.",
        description="Answers 202 with the run id as soon as the turn is running. 409 turn_in_progress while "
        "another turn holds the aggregate (nothing is written); repeating an op_id after the run has ended "
        "returns the original run and does not run the agent again. Watch the turn on the event stream.",
        response_model=TurnStartedResponse,
        status_code=202,
        tags=[name],
        responses=dict(ERROR_RESPONSES_WRITE),
        openapi_extra={EXTENSION: {"aggregate": name, "op": "start_turn"}},
    )


async def _run_record(runner: TurnRunner, type_name: str, aggregate_id: str, run_id: str) -> dict[str, Any] | None:
    async with asyncio.timeout(runner.config.store_deadline.total_seconds()):
        state = (await runner.service.get(type_name, aggregate_id, runner.system_principal)).aggregate
    return next((i for i in state.get(runner.config.runs_collection, []) if i["id"] == run_id), None)


def _stream_route(
    router: APIRouter,
    domain: Domain,
    runner: TurnRunner,
    principal_dependency: Callable[..., Any],
    at: AggregateType,
    ids: list[str],
    keepalive: float,
    poll_interval: float,
) -> None:
    principal_t = Annotated[Principal, Depends(principal_dependency)]
    name = at.name
    op = operation_id(domain, "stream_turns", name)
    ids.append(op)
    service = runner.service

    async def stream_turns(
        aggregate_id: str,
        request: Request,
        principal: principal_t,
        since_version: Annotated[
            str | None,
            Query(description="Resume after this state version. Wins over the Last-Event-ID header."),
        ] = None,
    ) -> StreamingResponse:
        since = _since(request, since_version)
        subscription = runner.subscribe(name, aggregate_id)
        handed_over = False
        try:
            # Subscribed first, so no turn event between here and the first read is missed. The outline read also
            # checks that `principal` may see the aggregate: a 404 comes before any streaming starts.
            current = (await _within(runner, service.outline(name, aggregate_id, principal))).version
            if since is not None and not 0 <= since <= current:
                raise ValidationFailedError(
                    f"since_version must be between 0 and {current}",
                    field=SINCE_VERSION,
                    current_version=current,
                    hint="Send the id of the last state frame you received, or leave it out to start from now.",
                )
            body = _events(
                runner, subscription, name, aggregate_id, principal, since, current, keepalive, poll_interval
            )
            handed_over = True
        except TimeoutError as err:
            raise DependencyUnavailableError("the aggregate could not be read in time") from err
        finally:
            if not handed_over:
                subscription.close()
        return StreamingResponse(
            body,
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    router.add_api_route(
        f"/{at.path}/{{aggregate_id}}/{TURNS}/events",
        stream_turns,
        methods=["GET"],
        operation_id=op,
        summary=f"Stream the {name}'s agent events and state changes (server-sent events).",
        description="Events: turn_started, reply_delta, tool_started, tool_finished, done, error, turn_ended "
        "(agent events, not replayed after a disconnect), frame and full (state; each carries `id: <version>` "
        "on the last frame of a version, so Last-Event-ID resumes exactly) and keepalive. A turn ends with "
        "exactly one turn_ended. The stream ends if the consumer falls too far behind: reconnect with "
        "since_version.",
        response_model=None,
        tags=[name],
        responses={
            200: {"description": "text/event-stream", "content": {"text/event-stream": {"schema": {"type": "string"}}}},
            **ERROR_RESPONSES_READ,
        },
        openapi_extra={EXTENSION: {"aggregate": name, "op": "stream"}},
    )


async def _within(runner: TurnRunner, awaitable: Any) -> Any:
    async with asyncio.timeout(runner.config.store_deadline.total_seconds()):
        return await awaitable


def _agent_event(envelope: Any) -> str:
    data = {"run_id": envelope.run_id, **envelope.event.model_dump(mode="json", exclude={"type"})}
    return sse(envelope.event.type, data)


async def _state_chunks(
    runner: TurnRunner, type_name: str, aggregate_id: str, principal: Principal, sent: int
) -> tuple[list[str], int]:
    """The state events after version `sent`, and the version they bring the client to."""
    change = await _within(runner, runner.service.changes(type_name, aggregate_id, sent, principal))
    if isinstance(change, FullView):
        return [sse("full", change.model_dump(mode="json"), change.version)], change.version
    assert isinstance(change, Delta)
    chunks: list[str] = []
    for index, frame in enumerate(change.frames):
        last_of_version = index + 1 == len(change.frames) or change.frames[index + 1].version != frame.version
        chunks.append(sse("frame", frame.model_dump(mode="json"), frame.version if last_of_version else None))
    # Advance by the frames actually in hand, not by `change.version`: the version is read before the frames, so a
    # commit landing between the two reads would otherwise be skipped for good.
    return chunks, max((f.version for f in change.frames), default=sent)


async def _events(
    runner: TurnRunner,
    subscription: Any,
    type_name: str,
    aggregate_id: str,
    principal: Principal,
    since: int | None,
    current: int,
    keepalive: float,
    poll_interval: float,
) -> AsyncIterator[str]:
    loop = asyncio.get_running_loop()
    sent = current if since is None else since
    last_write = loop.time()
    events = aiter(subscription)
    try:
        while True:
            try:
                chunks, sent = await _state_chunks(runner, type_name, aggregate_id, principal, sent)
            except (DomainError, TimeoutError):
                logger.exception("the state stream of %s %s ended: could not read changes", type_name, aggregate_id)
                return
            for chunk in chunks:
                yield chunk
            if chunks:
                last_write = loop.time()
            try:
                async with asyncio.timeout(poll_interval):
                    envelope = await anext(events)
            except TimeoutError:
                if loop.time() - last_write >= keepalive:
                    yield sse("keepalive", {})
                    last_write = loop.time()
                continue
            except StopAsyncIteration:
                if subscription.overflowed:
                    logger.warning("the stream of %s %s ended: the consumer fell behind", type_name, aggregate_id)
                return
            # The agent event is sent after the state it follows: the frames of a tool's write come before its
            # `tool_finished`, and the run record's end before `turn_ended`.
            try:
                chunks, sent = await _state_chunks(runner, type_name, aggregate_id, principal, sent)
            except (DomainError, TimeoutError):
                logger.exception("the state stream of %s %s ended: could not read changes", type_name, aggregate_id)
                return
            for chunk in chunks:
                yield chunk
            yield _agent_event(envelope)
            last_write = loop.time()
    finally:
        subscription.close()
