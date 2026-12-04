"""The turn module through its public interface: start, stream, reclaim, subscribe, close."""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import AsyncIterator, Sequence
from datetime import timedelta
from typing import Literal

import pytest

from agent_kit.port import (
    AgentErrorCode,
    AgentEvent,
    AgentRejectedError,
    AgentUnavailableError,
    AggregateRef,
    CredentialRefusedError,
    Done,
    ErrorEvent,
    HmacTurnCredentials,
    RefusalReason,
    ReplyDelta,
    ToolAccess,
    ToolCall,
    TranscriptEntry,
    TurnInput,
)
from agent_kit.testing import Callback, CallTool, FakeAgent, Hang, Raise, scripted_reply
from agent_kit.turns import (
    END_UNRECORDED,
    LOCK_LOST,
    STALLED,
    RenewableInMemoryTurnLock,
    TranscriptNotConfiguredError,
    TurnAbandonedError,
    TurnConfigError,
    TurnEnded,
    TurnRunner,
    TurnStream,
)
from domain_state.errors import (
    DependencyUnavailableError,
    DomainError,
    GuardFailedError,
    NotFoundError,
    TurnInProgressError,
)
from domain_state.ops import OpContext
from domain_state.ports import AllowAllAuthorizer
from domain_state.service import DomainService
from domain_state.turns import InMemoryTurnLock
from tests.agent_kit.turn_domain import SYSTEM, NotesSurface, domain
from tests.agent_kit.worlds import KEY, World, make
from tests.conftest import AGENT, OWNER

TIMEOUT = 5


async def drain(stream: TurnStream) -> list:
    async def collect() -> list:
        return [event async for event in stream]

    return await asyncio.wait_for(collect(), TIMEOUT)


async def start(runner: TurnRunner, world: World, text: str = "hello", **kwargs) -> TurnStream:
    return await runner.start("room", world.room, OWNER, TurnInput(text=text), **kwargs)


async def ended(stream: TurnStream) -> TurnEnded:
    return await asyncio.wait_for(stream.wait(), TIMEOUT)


class GatedAgent:
    """Yields `first`, waits for `gate`, then yields `rest`: lets a test act mid-turn."""

    name = "gated"
    stateful = True
    tool_mode: Literal["inline", "remote"] = "inline"

    def __init__(self, first: Sequence[AgentEvent], rest: Sequence[AgentEvent], *, then_hang: bool = False) -> None:
        self.first, self.rest, self.then_hang = list(first), list(rest), then_hang
        self.gate = asyncio.Event()

    async def run_turn(
        self,
        *,
        conversation_ref: str | None,
        turn: TurnInput,
        tools: ToolAccess,
        transcript: Sequence[TranscriptEntry] = (),
    ) -> AsyncIterator[AgentEvent]:
        for event in self.first:
            yield event
        await self.gate.wait()
        for event in self.rest:
            yield event
        if self.then_hang:
            await asyncio.Event().wait()


def types_of(events: list) -> list[str]:
    return [event.type for event in events]


# --- the happy path ---------------------------------------------------------------------------------


async def test_a_turn_records_a_run_runs_tools_as_the_agent_and_frees_the_lock(world, runners):
    script = [
        ReplyDelta(text="Adding "),
        CallTool("add_note", {"title": "Buy tape"}),
        ReplyDelta(text="done."),
        Done(conversation_ref="conv-1"),
    ]
    agent = FakeAgent(script)
    runner = make(runners, world, agent)

    stream = await start(runner, world)
    events = await drain(stream)

    assert types_of(events) == [
        "turn_started",
        "reply_delta",
        "tool_started",
        "tool_finished",
        "reply_delta",
        "done",
        "turn_ended",
    ]
    last = events[-1]
    assert (last.status, last.error_code, last.conversation_ref) == ("completed", None, "conv-1")
    [run] = await world.runs()
    assert (run["id"], run["status"], run["conversation_ref"]) == (stream.run_id, "completed", "conv-1")
    assert (run["kind"], run["agent"], run["started_by"]) == ("turn", "fake", OWNER.actor_id)
    assert run["error_code"] is None and run["duration_ms"] is not None

    [note] = (await world.state())["notes"]
    frames = await world.service.history("room", world.room, SYSTEM, item_id=note["id"])
    actor = frames[-1].actor
    assert (actor.agent_run_id, actor.actor_id, actor.role) == (stream.run_id, "agent-kit", "agent:author")

    second = await start(runner, world, "again")
    await drain(second)
    assert agent.calls[1].conversation_ref == "conv-1", "the next turn continues the stored conversation"


async def test_a_remote_agent_gets_the_endpoint_and_a_credential_that_acts_as_the_run(world, runners):
    async def use_harness(tools) -> None:
        claims = await runner.authenticate(tools.credential, aggregate=room_ref(world))
        result = await world.surface.execute(claims, ToolCall(call_id="c", name="add_note", arguments={"title": "x"}))
        assert not result.is_error

    agent = FakeAgent([Callback(use_harness), *scripted_reply("ok")], tool_mode="remote")
    runner = make(runners, world, agent)
    stream = await start(runner, world)
    await drain(stream)

    assert agent.calls[0].tools.endpoint == f"{world.surface.endpoint}/room/{world.room}", "the URL names the aggregate"
    [note] = (await world.state())["notes"]
    frame = (await world.service.history("room", world.room, SYSTEM, item_id=note["id"]))[-1]
    assert frame.actor.agent_run_id == stream.run_id


async def test_the_credential_is_scoped_to_the_run_and_aggregate(world, runners):
    seen = {}

    async def inspect(tools) -> None:
        seen["claims"] = await runner.authenticate(tools.credential, aggregate=room_ref(world))
        for other in (AggregateRef(type="room", id="elsewhere"), AggregateRef(type="other", id=world.room)):
            with pytest.raises(CredentialRefusedError) as refused:
                await runner.authenticate(tools.credential, aggregate=other)
            assert refused.value.reason is RefusalReason.wrong_aggregate

    agent = FakeAgent([Callback(inspect), *scripted_reply("ok")], tool_mode="remote")
    runner = make(runners, world, agent)
    stream = await start(runner, world)
    await drain(stream)
    claims = seen["claims"]
    assert (claims.user_id, claims.run_id, claims.aggregate_type, claims.aggregate_id) == (
        OWNER.actor_id,
        stream.run_id,
        "room",
        world.room,
    )


# --- one turn at a time -----------------------------------------------------------------------------


async def test_a_second_start_is_refused_and_writes_nothing(world, runners):
    runner = make(runners, world, FakeAgent([Hang()]))
    first = await start(runner, world)
    with pytest.raises(TurnInProgressError):
        await start(runner, world)
    assert [r["id"] for r in await world.runs()] == [first.run_id]


async def test_a_turn_by_someone_who_cannot_write_is_refused(world, runners):
    strict = DomainService(domain, world.store, _ReadOnly(), clock=world.clock, turn_lock=world.lock)
    runner = TurnRunner(
        strict,
        agent=FakeAgent(scripted_reply("x")),
        credentials=world.credentials,
        tools=world.surface,
        system_principal=SYSTEM,
    )
    with pytest.raises(NotFoundError):
        await runner.start("room", world.room, OWNER, TurnInput(text="hi"))
    assert await world.runs() == []


class _ReadOnly:
    async def can_read(self, principal, meta) -> bool:
        return True

    async def can_write(self, principal, meta) -> bool:
        return False


# --- heartbeat and deadlines ------------------------------------------------------------------------


async def test_every_event_renews_the_lock(world, runners):
    agent = GatedAgent([ReplyDelta(text="a")], [ReplyDelta(text="b")], then_hang=True)
    runner = make(runners, world, agent)
    stream = await start(runner, world)
    await asyncio.wait_for(anext(stream), TIMEOUT)  # turn_started
    await asyncio.wait_for(anext(stream), TIMEOUT)  # first delta

    world.clock.advance(seconds=100)
    agent.gate.set()
    await asyncio.wait_for(anext(stream), TIMEOUT)  # second delta: the lock now lasts to +220s, not +120s
    world.clock.advance(seconds=100)  # +200s
    with pytest.raises(TurnInProgressError):
        await start(runner, world)
    world.clock.advance(seconds=21)  # +221s: silent since +100s, so the lock has lapsed
    await runner.reclaim_stalled([("room", world.room)])
    assert [r["status"] for r in await world.runs()] == ["failed"]


async def test_a_silent_agent_is_failed_as_stalled_and_frees_the_lock(world, runners):
    runner = make(runners, world, FakeAgent([Hang()]), heartbeat_limit=timedelta(milliseconds=60))
    stream = await start(runner, world)
    result = await ended(stream)

    assert (result.status, result.error_code) == ("failed", STALLED)
    [run] = await world.runs()
    assert (run["status"], run["error_code"], run["conversation_ref"]) == ("failed", STALLED, None)
    again = await start(make(runners, world, FakeAgent(scripted_reply("ok"))), world)
    assert (await ended(again)).status == "completed"


async def test_a_slow_tool_call_does_not_stall_the_turn_but_hits_its_own_deadline(world, runners):
    world.surface.delay = 0.5
    agent = FakeAgent([CallTool("add_note", {"title": "slow"}), *scripted_reply("went on")])
    runner = make(
        runners,
        world,
        agent,
        heartbeat_limit=timedelta(seconds=30),
        tool_deadline=timedelta(milliseconds=50),
    )
    result = await ended(await start(runner, world))

    assert result.status == "completed"
    assert agent.tool_results[0].is_error and "timed out" in str(agent.tool_results[0].content)
    assert (await world.state())["notes"] == []


async def test_tool_activity_extends_the_silence_limit(world, runners):
    world.surface.delay = 0.15
    agent = FakeAgent([CallTool("add_note", {"title": "slow"}), *scripted_reply("fine")])
    runner = make(
        runners,
        world,
        agent,
        heartbeat_limit=timedelta(milliseconds=100),
        tool_deadline=timedelta(seconds=5),
    )
    result = await ended(await start(runner, world))
    assert result.status == "completed", "a tool that outlasts the silence limit is activity, not silence"


async def test_a_lost_lock_fails_the_turn_and_keeps_the_agents_ending_to_itself(world, runners):
    agent = GatedAgent([ReplyDelta(text="a")], [ReplyDelta(text="b"), Done(conversation_ref="c")])
    runner = make(runners, world, agent)
    stream = await start(runner, world)
    await asyncio.wait_for(anext(stream), TIMEOUT)
    await asyncio.wait_for(anext(stream), TIMEOUT)
    world.lock._held.clear()  # the lock is taken from under the turn (a lapsed lease handed to someone else)
    agent.gate.set()
    rest = await drain(stream)

    assert types_of(rest)[-1] == "turn_ended" and "done" not in types_of(rest), "no terminal event after the loss"
    result = rest[-1]
    assert (result.status, result.error_code, result.conversation_ref) == ("failed", LOCK_LOST, None)
    [run] = await world.runs()
    assert (run["status"], run["error_code"], run["conversation_ref"]) == ("failed", LOCK_LOST, None)
    assert await runner.reclaim_stalled([("room", world.room)]) == []


async def test_a_lost_lock_writes_no_transcript_for_a_stateless_agent(world, runners):
    class LosesThenFinishes:
        name = "stateless"
        stateful = False
        tool_mode: Literal["inline", "remote"] = "inline"

        async def run_turn(self, *, conversation_ref, turn, tools, transcript=()):
            yield ReplyDelta(text="a")
            world.lock._held.clear()
            yield Done(conversation_ref="c")  # the runner notices the loss when it renews for this event

    runner = make(runners, world, LosesThenFinishes(), transcript_collection="transcript")
    events = await drain(await start(runner, world))
    assert types_of(events)[-1] == "turn_ended" and "done" not in types_of(events)
    assert events[-1].error_code == LOCK_LOST and events[-1].conversation_ref is None
    assert (await world.state())["transcript"] == []
    [run] = await world.runs()
    assert (run["status"], run["conversation_ref"]) == ("failed", None)


# --- failures ---------------------------------------------------------------------------------------


async def test_an_error_event_fails_the_run_with_the_agents_code(world, runners):
    agent = FakeAgent([ReplyDelta(text="partial"), ErrorEvent(code="agent_rejected", message="no")])
    events = await drain(await start(make(runners, world, agent), world))
    assert types_of(events) == ["turn_started", "reply_delta", "error", "turn_ended"]
    assert events[-1].error_code == "agent_rejected"
    [run] = await world.runs()
    assert (run["status"], run["error_code"]) == ("failed", "agent_rejected")
    assert (
        await ended(await start(make(runners, world, FakeAgent(scripted_reply("ok"))), world))
    ).status == "completed"


async def test_a_raised_port_error_becomes_a_named_error(world, runners):
    for error, code in [
        (AgentUnavailableError("down"), "agent_unavailable"),
        (AgentRejectedError("no"), "agent_rejected"),
    ]:
        events = await drain(await start(make(runners, world, FakeAgent([Raise(error)])), world))
        assert (events[-2].type, events[-2].code.value, events[-1].error_code) == ("error", code, code)


async def test_a_crashing_plugin_fails_the_run_and_logs_the_traceback(world, runners, caplog):
    with caplog.at_level(logging.ERROR, logger="agent_kit"):
        events = await drain(await start(make(runners, world, FakeAgent([Raise(RuntimeError("kaboom"))])), world))
    assert events[-1].error_code == "agent_failed"
    assert [r.exc_info[0] for r in caplog.records if r.exc_info] == [RuntimeError]
    [run] = await world.runs()
    assert (run["status"], run["error_code"]) == ("failed", "agent_failed")


async def test_a_stream_that_ends_without_a_terminal_event_fails_the_run(world, runners):
    events = await drain(await start(make(runners, world, FakeAgent([ReplyDelta(text="half")])), world))
    assert events[-1].error_code == "agent_failed"
    assert (await world.runs())[0]["status"] == "failed"


async def test_a_failed_start_leaves_no_lock_and_no_running_record(world, runners):
    class Broken(HmacTurnCredentials):
        async def mint(self, *args, **kwargs):
            raise RuntimeError("no keys today")

    runner = TurnRunner(
        world.service,
        agent=FakeAgent(scripted_reply("x")),
        credentials=Broken(KEY, world.clock, agent_id="a", agent_role="agent:author"),
        tools=world.surface,
        system_principal=SYSTEM,
    )
    with pytest.raises(RuntimeError):
        await runner.start("room", world.room, OWNER, TurnInput(text="hi"))
    [run] = await world.runs()
    assert (run["status"], run["error_code"]) == ("failed", "turn_start_failed")
    assert (
        await ended(await start(make(runners, world, FakeAgent(scripted_reply("ok"))), world))
    ).status == "completed"


# --- restart ----------------------------------------------------------------------------------------


async def test_a_restart_mid_turn_ends_stalled_once_the_lock_lapses(world, runners):
    first = world.runner(FakeAgent([ReplyDelta(text="a"), Hang()]))
    stream = await start(first, world)
    await asyncio.wait_for(anext(stream), TIMEOUT)
    await first.aclose()
    with pytest.raises(TurnAbandonedError):
        await stream.wait()
    assert [r["status"] for r in await world.runs()] == ["running"]

    process = world.fresh_process()
    sweeper = make(runners, process, FakeAgent(scripted_reply("x")))
    assert await sweeper.reclaim_stalled([("room", world.room)]) == [], "the dead turn's lock has not lapsed yet"
    world.clock.advance(seconds=121)
    assert await sweeper.reclaim_stalled([("room", world.room)]) == [stream.run_id]
    [run] = await world.runs()
    assert (run["status"], run["error_code"]) == ("failed", STALLED)
    assert await sweeper.reclaim_stalled([("room", world.room)]) == []


async def test_the_next_start_stalls_a_dead_turn_before_its_own_run(world, runners):
    first = world.runner(FakeAgent([Hang()]))
    dead = await start(first, world)
    await first.aclose()
    world.clock.advance(seconds=121)

    process = world.fresh_process()
    result = await ended(await start(make(runners, process, FakeAgent(scripted_reply("ok"))), process))
    assert result.status == "completed"
    runs = {r["id"]: r for r in await world.runs()}
    assert (runs[dead.run_id]["status"], runs[dead.run_id]["error_code"]) == ("failed", STALLED)


async def test_reclaim_leaves_a_live_turn_alone(world, runners):
    runner = make(runners, world, FakeAgent([Hang()]))
    await start(runner, world)
    assert await runner.reclaim_stalled([("room", world.room)]) == []
    assert (await world.runs())[0]["status"] == "running"


# --- transcript for stateless agents ------------------------------------------------------------------


async def test_a_stateless_agent_is_given_the_prior_transcript(world, runners):
    agent = FakeAgent(scripted_reply("Hello there", "conv-1"), stateful=False)
    runner = make(runners, world, agent, transcript_collection="transcript")

    await drain(await start(runner, world, "hi"))
    await drain(await start(runner, world, "and again"))

    assert agent.calls[0].transcript == ()
    assert [(e.role, e.text) for e in agent.calls[1].transcript] == [("user", "hi"), ("assistant", "Hello there")]
    items = (await world.state())["transcript"]
    assert [(i["conversation_ref"], i["role"], i["text"]) for i in items] == [
        ("conv-1", "user", "hi"),
        ("conv-1", "assistant", "Hello there"),
        ("conv-1", "user", "and again"),
        ("conv-1", "assistant", "Hello there"),
    ]


async def test_a_stateful_agent_gets_no_transcript_and_writes_none(world, runners):
    agent = FakeAgent(scripted_reply("Hi"))
    runner = make(runners, world, agent, transcript_collection="transcript")
    await drain(await start(runner, world))
    await drain(await start(runner, world))
    assert agent.calls[1].transcript == () and (await world.state())["transcript"] == []


async def test_a_failed_turn_writes_no_transcript(world, runners):
    agent = FakeAgent([ReplyDelta(text="x"), ErrorEvent(code="agent_failed", message="no")], stateful=False)
    await drain(await start(make(runners, world, agent, transcript_collection="transcript"), world))
    assert (await world.state())["transcript"] == []


async def test_a_stateless_agent_needs_a_transcript_collection(world, runners):
    runner = make(runners, world, FakeAgent(scripted_reply("x"), stateful=False))
    with pytest.raises(TranscriptNotConfiguredError):
        await start(runner, world)
    assert await world.runs() == []


# --- who may write the records ----------------------------------------------------------------------


async def test_an_agent_cannot_write_or_finish_run_records(world, runners):
    stream = await start(make(runners, world, FakeAgent([Hang()])), world)
    agent_ctx = OpContext(principal=AGENT, op_id=uuid.uuid4().hex)
    with pytest.raises(GuardFailedError):
        await world.service.call_verb(
            "room",
            world.room,
            "finish_turn_run",
            agent_ctx,
            collection="runs",
            item_id=stream.run_id,
            args={"status": "completed"},
        )
    with pytest.raises(GuardFailedError):
        await world.service.call_verb(
            "room", world.room, "start_turn_run", agent_ctx, args={"agent": "x", "started_by": "y"}
        )
    with pytest.raises(GuardFailedError):
        await world.service.call_verb(
            "room",
            world.room,
            "append_transcript",
            agent_ctx,
            args={"conversation_ref": "c", "run_id": "r", "entries": [{"role": "user", "text": "forged"}]},
        )


# --- subscribe --------------------------------------------------------------------------------------


async def test_subscribers_see_every_event_of_every_turn_on_the_aggregate(world, runners):
    runner = make(runners, world, FakeAgent(scripted_reply("Hello there")))
    seen = []
    async with runner.subscribe("room", world.room) as sub, runner.subscribe("room", "elsewhere") as unrelated:
        stream = await start(runner, world)
        async for envelope in sub:
            seen.append(envelope)
            if envelope.event.type == "turn_ended":
                break
        assert unrelated._queue.empty()
    assert {e.run_id for e in seen} == {stream.run_id}
    assert types_of([e.event for e in seen]) == ["turn_started", "reply_delta", "reply_delta", "done", "turn_ended"]


async def test_the_terminal_event_arrives_after_the_lock_is_released(world, runners):
    runner = make(runners, world, FakeAgent(scripted_reply("ok")))
    stream = await start(runner, world)
    async for event in stream:
        if event.type == "done":
            second = await start(runner, world, "next")  # a client reacting to done may start at once
            break
    await drain(second)


# --- logs -------------------------------------------------------------------------------------------


async def test_no_credential_prompt_or_reply_reaches_the_log(world, runners, caplog):
    tokens: list[str] = []
    mint = world.credentials.mint

    async def spy(*args, **kwargs):
        minted = await mint(*args, **kwargs)
        tokens.append(minted.token.get_secret_value())
        return minted

    world.credentials.mint = spy
    agent = FakeAgent([CallTool("add_note", {"title": "t"}), *scripted_reply("a distinctive reply")])
    with caplog.at_level(logging.DEBUG):
        await drain(await start(make(runners, world, agent), world, "a distinctive prompt"))
    assert tokens and (await world.state())["notes"], "the tool ran with a credential"
    for secret in [*tokens, KEY.get_secret_value(), "a distinctive prompt", "a distinctive reply"]:
        assert secret not in caplog.text


# --- wiring errors ----------------------------------------------------------------------------------


async def test_the_runner_refuses_a_lock_that_cannot_renew(world):
    plain = DomainService(domain, world.store, AllowAllAuthorizer(), clock=world.clock, turn_lock=InMemoryTurnLock())
    with pytest.raises(TurnConfigError):
        TurnRunner(
            plain,
            agent=FakeAgent([]),
            credentials=world.credentials,
            tools=world.surface,
            system_principal=SYSTEM,
        )


async def test_the_runner_refuses_a_non_system_principal_and_a_remote_agent_without_an_endpoint(world):
    with pytest.raises(TurnConfigError):
        TurnRunner(
            world.service,
            agent=FakeAgent([]),
            credentials=world.credentials,
            tools=world.surface,
            system_principal=OWNER,
        )

    class NoEndpoint(NotesSurface):
        endpoint = None

    with pytest.raises(TurnConfigError):
        TurnRunner(
            world.service,
            agent=FakeAgent([], tool_mode="remote"),
            credentials=world.credentials,
            tools=NoEndpoint(world.service),
            system_principal=SYSTEM,
        )


async def test_a_closed_runner_starts_nothing(world):
    runner = world.runner(FakeAgent(scripted_reply("x")))
    await runner.aclose()
    with pytest.raises(TurnConfigError):
        await start(runner, world)


# --- a credential lives only as long as its run (B1, S4) ---------------------------------------------


def room_ref(world: World) -> AggregateRef:
    return AggregateRef(type="room", id=world.room)


async def refusal_of(runner: TurnRunner, token, world: World) -> RefusalReason:
    with pytest.raises(CredentialRefusedError) as refused:
        await runner.authenticate(token, aggregate=room_ref(world))
    return refused.value.reason


async def test_a_credential_is_refused_once_its_run_has_ended(world, runners):
    captured = {}

    async def grab(tools) -> None:
        captured["token"] = tools.credential

    runner = make(runners, world, FakeAgent([Callback(grab), *scripted_reply("one")], tool_mode="remote"))
    await ended(await start(runner, world))
    second = await start(make(runners, world, FakeAgent([Hang()])), world, "again")  # now holds the lock

    assert await refusal_of(runner, captured["token"], world) is RefusalReason.run_ended
    assert (await world.state())["notes"] == []
    assert (await world.runs())[-1]["id"] == second.run_id


async def test_a_failed_or_stalled_runs_credential_is_refused_at_once(world, runners):
    captured = {}

    async def grab(tools) -> None:
        captured["token"] = tools.credential

    runner = make(
        runners,
        world,
        FakeAgent([Callback(grab), Hang()], tool_mode="remote"),
        heartbeat_limit=timedelta(milliseconds=60),
    )
    assert (await ended(await start(runner, world))).error_code == STALLED
    assert await refusal_of(runner, captured["token"], world) is RefusalReason.run_ended

    # and a dead turn's run, failed by the next start from another process, is refused by that process too
    dead = world.runner(FakeAgent([Callback(grab), Hang()], tool_mode="remote"))
    await start(dead, world)
    await asyncio.sleep(0)
    await dead.aclose()
    world.clock.advance(seconds=121)
    process = world.fresh_process()
    other = make(runners, process, FakeAgent(scripted_reply("ok")))
    await ended(await start(other, process))
    assert await refusal_of(other, captured["token"], process) is RefusalReason.run_ended


class StoppedEnd:
    """Makes writing a run's end hang until released: the window between a turn being over and its record saying so."""

    def __init__(self, world: World) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        real = world.service.call_verb

        async def call_verb(type_name, aggregate_id, verb, *args, **kwargs):
            if verb == "finish_turn_run":
                self.started.set()
                await self.release.wait()
            return await real(type_name, aggregate_id, verb, *args, **kwargs)

        world.service.call_verb = call_verb


class Stubborn:
    """An inline agent that swallows its cancellation and keeps its tools until told to stop."""

    name = "stubborn"
    stateful = True
    tool_mode: Literal["inline", "remote"] = "inline"

    def __init__(self) -> None:
        self.release = asyncio.Event()
        self.tools: ToolAccess | None = None

    async def run_turn(self, *, conversation_ref, turn, tools, transcript=()):
        self.tools = tools
        yield ReplyDelta(text="a")
        while not self.release.is_set():
            try:
                await asyncio.sleep(0.01)
            except asyncio.CancelledError:
                continue  # swallows the runner's cancellation and carries on
        yield Done(conversation_ref="c")


async def test_a_producer_that_ignores_cancellation_loses_its_credential(world, runners):
    """While the end is not yet on record the lock is still held and renews, and the record says `running`: only the
    runner's own knowledge that the turn is over stops the agent's inline tools."""
    end = StoppedEnd(world)
    agent = Stubborn()
    runner = make(
        runners, world, agent, heartbeat_limit=timedelta(milliseconds=60), close_deadline=timedelta(milliseconds=20)
    )
    stream = await start(runner, world)
    try:
        await asyncio.wait_for(end.started.wait(), TIMEOUT)
        assert [r["status"] for r in await world.runs()] == ["running"]
        try:
            during = await agent.tools.execute(ToolCall(call_id="1", name="add_note", arguments={"title": "during"}))
        finally:
            end.release.set()
        assert during.is_error and during.content["error"]["code"] == "credential_refused"
        assert (await ended(stream)).error_code == STALLED
        late = await agent.tools.execute(ToolCall(call_id="2", name="add_note", arguments={"title": "late"}))
        assert late.is_error and late.content["error"]["code"] == "credential_refused"
        assert (await world.state())["notes"] == []
    finally:
        end.release.set()
        agent.release.set()


async def test_authenticate_refuses_a_turn_that_is_over_before_its_end_is_recorded(world, runners):
    """The in-process `over` guard alone: the record still says `running` and the lock still renews."""
    end = StoppedEnd(world)
    captured = {}

    async def grab(tools) -> None:
        captured["token"] = tools.credential

    runner = make(
        runners,
        world,
        FakeAgent([Callback(grab), Hang()], tool_mode="remote"),
        heartbeat_limit=timedelta(milliseconds=60),
    )
    stream = await start(runner, world)
    await asyncio.wait_for(end.started.wait(), TIMEOUT)
    try:
        assert await refusal_of(runner, captured["token"], world) is RefusalReason.run_ended
    finally:
        end.release.set()
    await ended(stream)


async def test_inline_tools_are_refused_once_the_lock_is_lost(world, runners):
    seen = {}

    class LosesTheLock:
        name = "loses"
        stateful = True
        tool_mode: Literal["inline", "remote"] = "inline"

        async def run_turn(self, *, conversation_ref, turn, tools, transcript=()):
            yield ReplyDelta(text="a")
            await asyncio.sleep(0.05)  # the runner has taken the event and is waiting: nothing else touches the lock
            world.lock._held.clear()  # the lease is taken from under the turn, then the agent calls a tool
            seen["result"] = await tools.execute(ToolCall(call_id="1", name="add_note", arguments={"title": "x"}))
            yield Done(conversation_ref="c")

    result = await ended(await start(make(runners, world, LosesTheLock()), world))
    assert result.error_code == LOCK_LOST
    assert seen["result"].is_error and seen["result"].content["error"]["code"] == "credential_refused"
    assert (await world.state())["notes"] == []


# --- start is idempotent on op_id (B2) -----------------------------------------------------------------


async def test_a_replayed_start_returns_the_original_run_without_running_the_agent(world, runners):
    first_agent = FakeAgent(scripted_reply("one", "conv-1"))
    first = await start(make(runners, world, first_agent), world, op_id="op-1")
    original = await ended(first)

    second_agent = FakeAgent(scripted_reply("two", "conv-2"))
    replay = await start(make(runners, world, second_agent), world, op_id="op-1")
    result = await ended(replay)

    assert replay.run_id == first.run_id and replay.replayed and not first.replayed
    assert second_agent.calls == [], "the agent must not run again"
    assert (result.status, result.error_code, result.conversation_ref) == (
        original.status,
        original.error_code,
        original.conversation_ref,
    )
    assert [r["id"] for r in await world.runs()] == [first.run_id]
    assert (await world.runs())[0]["status"] == "completed"
    assert types_of(await drain(replay)) == ["turn_ended"]
    # the lock is free again for a genuinely new turn
    assert (await ended(await start(make(runners, world, FakeAgent(scripted_reply("three"))), world))).status == (
        "completed"
    )


async def test_a_replayed_start_after_a_failed_turn_reports_the_failure(world, runners):
    failing = FakeAgent([ErrorEvent(code="agent_rejected", message="no")])
    first = await start(make(runners, world, failing), world, op_id="op-2")
    await ended(first)
    agent = FakeAgent(scripted_reply("two"))
    result = await ended(await start(make(runners, world, agent), world, op_id="op-2"))
    assert (result.status, result.error_code) == ("failed", "agent_rejected")
    assert agent.calls == []


# --- a hung backend ends the turn instead of hanging it (S3) -------------------------------------------


class HangingLock(RenewableInMemoryTurnLock):
    """A lock backend that stops answering renew (or release) once told to."""

    hang_renew = False
    hang_release = False
    hang_holder = False

    async def holder(self, key, *, now):
        if self.hang_holder:
            await asyncio.Event().wait()
        return await super().holder(key, now=now)

    async def renew(self, key, token, *, ttl, now):
        if self.hang_renew:
            await asyncio.Event().wait()
        return await super().renew(key, token, ttl=ttl, now=now)

    async def release(self, key, token):
        if self.hang_release:
            await asyncio.Event().wait()
        await super().release(key, token)


def hung_world(world: World) -> tuple[World, HangingLock]:
    lock = HangingLock()
    service = DomainService(domain, world.store, AllowAllAuthorizer(), clock=world.clock, turn_lock=lock)
    credentials = HmacTurnCredentials(KEY, world.clock, agent_id="agent-kit", agent_role="agent:author")
    return World(service, lock, world.clock, credentials, NotesSurface(service), world.room, world.store), lock


async def test_a_lock_whose_renew_never_returns_still_ends_the_turn(world, runners):
    hung, lock = hung_world(world)
    agent = GatedAgent([ReplyDelta(text="a")], [ReplyDelta(text="b"), Done(conversation_ref="c")])
    runner = make(runners, hung, agent, store_deadline=timedelta(milliseconds=50))
    stream = await start(runner, hung)
    await asyncio.wait_for(anext(stream), TIMEOUT)
    await asyncio.wait_for(anext(stream), TIMEOUT)
    lock.hang_renew = True
    agent.gate.set()
    result = await ended(stream)
    assert (result.status, result.error_code) == ("failed", LOCK_LOST)
    [run] = await hung.runs()
    assert (run["status"], run["error_code"], run["conversation_ref"]) == ("failed", LOCK_LOST, None)


async def test_a_hung_release_or_record_write_still_ends_the_turn(world, runners):
    hung, lock = hung_world(world)
    lock.hang_release = True
    real = hung.service.call_verb

    async def call_verb(type_name, aggregate_id, verb, *args, **kwargs):
        if verb == "finish_turn_run":
            await asyncio.Event().wait()
        return await real(type_name, aggregate_id, verb, *args, **kwargs)

    hung.service.call_verb = call_verb
    runner = make(runners, hung, FakeAgent(scripted_reply("ok")), store_deadline=timedelta(milliseconds=50))
    events = await drain(await start(runner, hung))
    assert types_of(events)[-1] == "turn_ended", "the client is told the turn ended even if the backend hangs"
    assert [r["status"] for r in await hung.runs()] == ["running"], "the record is left for reclaim_stalled"


async def test_a_hung_transcript_write_fails_the_turn(world, runners):
    hung, _ = hung_world(world)
    real = hung.service.call_verb

    async def call_verb(type_name, aggregate_id, verb, *args, **kwargs):
        if verb == "append_transcript":
            await asyncio.Event().wait()
        return await real(type_name, aggregate_id, verb, *args, **kwargs)

    hung.service.call_verb = call_verb
    agent = FakeAgent(scripted_reply("ok"), stateful=False)
    runner = make(runners, hung, agent, transcript_collection="transcript", store_deadline=timedelta(milliseconds=50))
    result = await ended(await start(runner, hung))
    assert (result.status, result.error_code) == ("failed", "transcript_write_failed")


# --- an end the store cannot record is not a success (N1) ------------------------------------------------


class BrokenEnd:
    """Writing a run's end hangs or raises for `failures` attempts (None: until `heal()`), then works."""

    def __init__(self, world: World, mode: Literal["hang", "raise"], failures: int | None = None) -> None:
        self.mode, self.failures, self.attempts = mode, failures, 0
        self.healed = False
        real = world.service.call_verb

        async def call_verb(type_name, aggregate_id, verb, *args, **kwargs):
            if verb == "finish_turn_run" and not self.healed:
                self.attempts += 1
                if self.failures is None or self.attempts <= self.failures:
                    if self.mode == "hang":
                        await asyncio.Event().wait()
                    raise DomainError("the store is down")
            return await real(type_name, aggregate_id, verb, *args, **kwargs)

        world.service.call_verb = call_verb

    def heal(self) -> None:
        self.healed = True


@pytest.mark.parametrize("mode", ["hang", "raise"])
async def test_an_end_the_store_cannot_record_is_not_reported_as_completed(world, runners, mode):
    broken = BrokenEnd(world, mode)
    captured = {}

    async def grab(tools) -> None:
        captured["token"] = tools.credential

    runner = make(
        runners,
        world,
        FakeAgent([Callback(grab), *scripted_reply("one")], tool_mode="remote"),
        store_deadline=timedelta(milliseconds=50),
    )
    events = await drain(await start(runner, world))
    result = events[-1]
    assert (result.status, result.error_code, result.conversation_ref) == ("failed", END_UNRECORDED, None)
    assert "done" not in types_of(events), "the agent's success is not forwarded when the end is not on record"
    await asyncio.sleep(0)  # the turn is forgotten by the runner
    assert runner._turns == {}

    broken.heal()  # the store recovers; the record still says running
    assert [r["status"] for r in await world.runs()] == ["running"]
    assert await refusal_of(runner, captured["token"], world) is RefusalReason.run_ended
    written = await world.surface.execute(
        (await world.credentials.verify(captured["token"], aggregate=room_ref(world))),
        ToolCall(call_id="1", name="add_note", arguments={"title": "after end"}),
    )
    assert not written.is_error, "the surface itself checks nothing: only authenticate stands in the way"
    assert (await world.state())["notes"][0]["title"] == "after end"


async def test_the_end_write_is_retried_once_before_the_turn_is_called_unrecorded(world, runners):
    broken = BrokenEnd(world, "raise", failures=1)
    runner = make(runners, world, FakeAgent(scripted_reply("one", "conv-1")))
    result = await ended(await start(runner, world))
    assert (result.status, result.conversation_ref) == ("completed", "conv-1")
    assert broken.attempts == 2
    [run] = await world.runs()
    assert (run["status"], run["conversation_ref"]) == ("completed", "conv-1")


async def test_an_unrecorded_end_is_refused_elsewhere_at_once_because_the_lock_is_free(world, runners):
    """The record still says `running`, but the owner released the lock, so another process refuses the credential
    immediately (#55): it asks the lock, not just the record."""
    BrokenEnd(world, "raise")
    captured = {}

    async def grab(tools) -> None:
        captured["token"] = tools.credential

    runner = make(runners, world, FakeAgent([Callback(grab), *scripted_reply("one")], tool_mode="remote"))
    stream = await start(runner, world)
    result = await ended(stream)
    assert result.error_code == END_UNRECORDED
    assert [r["status"] for r in await world.runs()] == ["running"]
    process = world.fresh_process()
    other = make(runners, process, FakeAgent(scripted_reply("x")))
    assert await refusal_of(other, captured["token"], process) is RefusalReason.run_ended


async def test_a_credential_is_refused_when_the_lock_lapsed_though_the_record_says_running(world, runners):
    """A dead owner: nothing renews the lock, it lapses, the record is never written. Once the lock is free the
    credential is refused by every process, with no sweep needed."""
    captured = {}

    async def grab(tools) -> None:
        captured["token"] = tools.credential

    dead = world.runner(FakeAgent([Callback(grab), Hang()], tool_mode="remote"))
    await start(dead, world)
    await asyncio.sleep(0)
    await dead.aclose()
    process = world.fresh_process()
    other = make(runners, process, FakeAgent(scripted_reply("x")))
    assert (await other.authenticate(captured["token"], aggregate=room_ref(process))).run_id
    world.clock.advance(seconds=121)  # the heartbeat limit: the lock lapses
    assert [r["status"] for r in await world.runs()] == ["running"]
    assert await refusal_of(other, captured["token"], process) is RefusalReason.run_ended


async def test_a_credential_is_refused_once_a_different_turn_holds_the_lock(world, runners):
    """B1: "some turn holds the lock" is not "this turn holds it". Run X dies and its lock lapses; another turn
    takes the lock before anyone marked X stalled. X's credential is refused, in every process."""
    captured = {}

    async def grab(tools) -> None:
        captured["token"] = tools.credential

    dead = world.runner(FakeAgent([Callback(grab), Hang()], tool_mode="remote"))
    await start(dead, world)
    await asyncio.sleep(0)
    await dead.aclose()
    process = world.fresh_process()
    other = make(runners, process, FakeAgent(scripted_reply("x")))
    assert (await other.authenticate(captured["token"], aggregate=room_ref(process))).run_id
    world.clock.advance(seconds=121)  # X's lock lapses
    successor = await world.service.begin_turn("room", world.room, OWNER)  # a new holder; X is not yet stalled
    assert [r["status"] for r in await world.runs()] == ["running"]
    assert await refusal_of(other, captured["token"], process) is RefusalReason.run_ended
    assert await refusal_of(dead, captured["token"], world) is RefusalReason.run_ended
    await world.service.end_turn("room", world.room, successor.token, OWNER)


async def test_a_start_is_refused_when_the_run_left_behind_cannot_be_marked_stalled(world, runners):
    """B1: X's end is not on record and the store will not take the stall write either. A new run must not start
    over X (that would leave two `running` records while the new run holds the lock): it gets 503 and X's
    credential stays refused."""
    broken = BrokenEnd(world, "raise")
    captured = {}

    async def grab(tools) -> None:
        captured["token"] = tools.credential

    first = make(runners, world, FakeAgent([Callback(grab), *scripted_reply("one")], tool_mode="remote"))
    assert (await ended(await start(first, world))).error_code == END_UNRECORDED
    second = make(runners, world, FakeAgent(scripted_reply("two")))
    with pytest.raises(DependencyUnavailableError):
        await start(second, world)
    assert [r["status"] for r in await world.runs()] == ["running"], "no second run was written"
    process = world.fresh_process()
    other = make(runners, process, FakeAgent(scripted_reply("x")))
    assert await refusal_of(other, captured["token"], process) is RefusalReason.run_ended
    broken.heal()
    assert (await ended(await start(second, world))).status == "completed"


async def test_a_run_keeps_a_digest_of_its_lock_token_never_the_token(world, runners):
    seen = {}

    async def look(tools) -> None:
        held = await world.service.turn_holder("room", world.room)
        seen["token"] = held
        seen["state"] = repr(await world.state())

    runner = make(runners, world, FakeAgent([Callback(look), *scripted_reply("one")], tool_mode="remote"))
    await ended(await start(runner, world))
    assert seen["token"] is not None and seen["token"] not in seen["state"]
    assert "lock_digest" in seen["state"]


async def _unbound_run(world: World) -> str:
    """A running record that never got its lock digest (the bind skipped), as a hand-written record would be."""
    result = await world.service.call_verb(
        "room",
        world.room,
        "start_turn_run",
        OpContext(principal=SYSTEM, op_id=uuid.uuid4().hex),
        args={"agent": "fake", "started_by": OWNER.actor_id},
    )
    return next(c.id for c in result.changed if c.collection == "runs" and c.item is not None)


async def test_a_running_run_with_no_lock_digest_is_refused_though_its_lock_is_held(world, runners):
    """R5-1: the lock is held and the credential is valid and the record says running, so only the missing digest
    can refuse it. `start` never leaves this state (it mints after the bind); a hand-written record could."""
    run_id = await _unbound_run(world)
    held = await world.service.begin_turn("room", world.room, OWNER)
    token = (await world.credentials.mint(OWNER, room_ref(world), run_id, timedelta(minutes=5))).token
    runner = make(runners, world, FakeAgent(scripted_reply("x")))
    assert (await world.runs())[-1]["lock_digest"] is None
    assert await refusal_of(runner, token, world) is RefusalReason.run_ended
    await world.service.end_turn("room", world.room, held.token, OWNER)


async def _bind(world: World, run_id: str, digest: str) -> None:
    await world.service.call_verb(
        "room",
        world.room,
        "bind_turn_lock",
        OpContext(principal=SYSTEM, op_id=uuid.uuid4().hex),
        collection="runs",
        item_id=run_id,
        args={"lock_digest": digest},
    )


async def test_a_run_is_bound_to_its_lock_only_once(world, runners):
    run_id = await _unbound_run(world)
    await _bind(world, run_id, "a" * 64)
    with pytest.raises(GuardFailedError):
        await _bind(world, run_id, "b" * 64)
    assert (await world.runs())[-1]["lock_digest"] == "a" * 64


async def test_a_finished_run_cannot_be_bound_to_a_lock(world, runners):
    run_id = await _unbound_run(world)
    await world.service.call_verb(
        "room",
        world.room,
        "finish_turn_run",
        OpContext(principal=SYSTEM, op_id=uuid.uuid4().hex),
        collection="runs",
        item_id=run_id,
        args={"status": "failed", "error_code": "x"},
    )
    with pytest.raises(GuardFailedError):
        await _bind(world, run_id, "c" * 64)
    assert (await world.runs())[-1]["lock_digest"] is None


async def test_a_lock_backend_that_hangs_on_the_holder_query_does_not_accept(world, runners):
    hung, lock = hung_world(world)
    captured = {}
    got = asyncio.Event()

    async def grab(tools) -> None:
        captured["token"] = tools.credential
        got.set()

    runner = make(
        runners,
        hung,
        FakeAgent([Callback(grab), Hang()], tool_mode="remote"),
        store_deadline=timedelta(milliseconds=50),
    )
    await start(runner, hung)
    await asyncio.wait_for(got.wait(), TIMEOUT)
    assert (await runner.authenticate(captured["token"], aggregate=room_ref(hung))).run_id
    lock.hang_holder = True
    # Its own outer limit: if the runner's `store_deadline` regresses, the call hangs and this fails (a bare
    # `pytest.raises(TimeoutError)` would also pass on the outer limit, so the elapsed time is checked too).
    began = time.monotonic()
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(runner.authenticate(captured["token"], aggregate=room_ref(hung)), timeout=TIMEOUT)
    assert time.monotonic() - began < TIMEOUT / 2, "the runner's own deadline ended it, not the test's limit"


# --- no window while the producer is being stopped (N2) ------------------------------------------------


async def test_other_processes_refuse_the_credential_while_a_stubborn_producer_is_stopped(world, runners):
    """The record is failed before the runner waits `close_deadline` for the agent to stop, so a second process
    refuses the credential at once, not 10 s later."""
    release = asyncio.Event()
    captured = {}

    class StubbornRemote:
        name = "stubborn-remote"
        stateful = True
        tool_mode: Literal["inline", "remote"] = "remote"

        async def run_turn(self, *, conversation_ref, turn, tools, transcript=()):
            captured["token"] = tools.credential
            yield ReplyDelta(text="a")
            while not release.is_set():
                try:
                    await asyncio.sleep(0.01)
                except asyncio.CancelledError:
                    continue
            yield Done(conversation_ref="c")

    runner = make(
        runners,
        world,
        StubbornRemote(),
        heartbeat_limit=timedelta(milliseconds=60),
        close_deadline=timedelta(seconds=2),
    )
    stream = await start(runner, world)
    process = world.fresh_process()
    other = make(runners, process, FakeAgent(scripted_reply("x")))
    deadline = asyncio.get_running_loop().time() + 1
    try:
        while [r["status"] for r in await world.runs()] == ["running"]:
            assert asyncio.get_running_loop().time() < deadline, "the record was not failed before close_deadline"
            await asyncio.sleep(0.01)
        assert not stream._finished.is_set(), "the runner is still waiting for the producer"
        assert await refusal_of(other, captured["token"], process) is RefusalReason.run_ended
    finally:
        release.set()
    assert (await ended(stream)).error_code == STALLED


# --- the credential check has a deadline (N5) -----------------------------------------------------------


async def test_a_credential_port_that_hangs_does_not_hang_authenticate(world, runners):
    class HangingVerify(HmacTurnCredentials):
        async def verify(self, credential, *, aggregate, run_id=None):
            await asyncio.Event().wait()

    runner = make(runners, world, FakeAgent(scripted_reply("x")), store_deadline=timedelta(milliseconds=50))
    runner.credentials = HangingVerify(KEY, world.clock, agent_id="agent-kit", agent_role="agent:author")
    loop = asyncio.get_running_loop()
    began = loop.time()
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(runner.authenticate("ak1.a.b", aggregate=room_ref(world)), 1)
    assert loop.time() - began < 0.5, "the runner's own deadline fired, not the caller's"


# --- housekeeping -----------------------------------------------------------------------------------------


async def test_a_finished_turn_is_forgotten_by_the_runner(world, runners):
    runner = make(runners, world, FakeAgent(scripted_reply("ok")))
    await ended(await start(runner, world))
    await asyncio.sleep(0)  # the done-callback that prunes runs on the loop's next turn
    assert runner._turns == {}


async def test_a_subscriber_that_falls_too_far_behind_is_dropped(world, runners):
    runner = make(runners, world, FakeAgent(scripted_reply("one two three four")), subscriber_queue=3)
    async with runner.subscribe("room", world.room) as slow:
        await ended(await start(runner, world))
        backlog = await asyncio.wait_for(_collect(slow), TIMEOUT)
    assert slow.overflowed and backlog == [], "the backlog is discarded and the iteration ends"
    assert runner._hub == {}


async def _collect(subscription) -> list:
    return [envelope async for envelope in subscription]


# --- the lock lapses before the watchdog fires -----------------------------------------------------------


async def test_a_stalled_turn_whose_lock_already_lapsed_does_not_disturb_the_next_holder(world, runners):
    """The lock runs on the injected clock and the watchdog on loop time. Here the clock jumps past the lock's
    expiry while the agent is silent: another process takes the aggregate and stalls the dead run, and only then
    does the first runner's watchdog fire. It must end its own turn without touching the new holder's lock."""
    first = make(runners, world, FakeAgent([Hang()]), heartbeat_limit=timedelta(milliseconds=150))
    stalled = await start(first, world)
    world.clock.advance(seconds=121)  # the lock lapsed, though the watchdog has not fired yet

    process = world.fresh_process()
    second = make(runners, process, FakeAgent([Hang()]))
    taken_over = await start(second, process)  # takes the lapsed lock, stalls the first run

    result = await ended(stalled)
    assert (result.status, result.error_code) == ("failed", STALLED)
    runs = {r["id"]: r for r in await world.runs()}
    assert (runs[stalled.run_id]["status"], runs[stalled.run_id]["error_code"]) == ("failed", STALLED)
    assert runs[taken_over.run_id]["status"] == "running"
    with pytest.raises(TurnInProgressError):
        await start(make(runners, world, FakeAgent(scripted_reply("x"))), world)  # the new holder still holds it


# --- a sweep and the owner end one run under one operation id (#54) ------------------------------------------


async def test_a_sweep_ending_a_run_before_its_owner_leaves_one_ending_and_no_error(world, runners, caplog):
    """The lock lapsed, another process swept the run as stalled, and only then did the owner try to end it. The
    owner reports the ending that is on record, labels nothing unrecorded and logs no traceback."""
    agent = GatedAgent([ReplyDelta(text="a")], [ReplyDelta(text="b"), Done(conversation_ref="c")])
    owner = make(runners, world, agent)
    stream = await start(owner, world)
    await asyncio.wait_for(anext(stream), TIMEOUT)
    await asyncio.wait_for(anext(stream), TIMEOUT)
    world.clock.advance(seconds=121)  # the lock lapses
    process = world.fresh_process()
    sweeper = make(runners, process, FakeAgent(scripted_reply("x")))
    assert await sweeper.reclaim_stalled([("room", world.room)]) == [stream.run_id]

    caplog.clear()
    with caplog.at_level(logging.INFO):
        agent.gate.set()
        rest = await drain(stream)

    result = rest[-1]
    assert (result.status, result.error_code, result.conversation_ref) == ("failed", STALLED, None)
    assert result.error_code != END_UNRECORDED
    assert "done" not in types_of(rest), "the agent's ending is not forwarded when another ending is on record"
    [run] = await world.runs()
    assert (run["status"], run["error_code"]) == ("failed", STALLED)
    assert stream.run_id not in owner._unrecorded
    assert [r for r in caplog.records if r.levelno >= logging.ERROR or r.exc_info] == []


# --- what the unrecorded end replaces, and how long its window is (#54) --------------------------------------


async def test_an_unrecorded_end_replaces_only_a_completed_turns_ending(world, runners):
    """`turn_end_unrecorded` stands in for a success the record cannot confirm. A turn that failed keeps its own
    error code even when its end cannot be recorded either; this process refuses its credential all the same."""
    BrokenEnd(world, "raise")
    runner = make(runners, world, FakeAgent([ErrorEvent(code=AgentErrorCode.agent_rejected, message="no")]))
    result = await ended(await start(runner, world))
    assert (result.status, result.error_code) == ("failed", "agent_rejected")
    assert [r["status"] for r in await world.runs()] == ["running"]


async def test_the_window_for_an_unrecorded_end_is_up_to_three_store_deadlines(world, runners):
    """Between the turn being over and its lock being released: the transcript write and two attempts at the end
    write, each up to `store_deadline`. The owner refuses the credential throughout; another process accepts it
    until the lock is released, which is when `turn_ended` is sent (#55)."""
    deadline = 0.05
    BrokenEnd(world, "hang")
    wrapped = world.service.call_verb

    async def both(type_name, aggregate_id, verb, *args, **kwargs):
        if verb == "append_transcript":
            await asyncio.Event().wait()
        return await wrapped(type_name, aggregate_id, verb, *args, **kwargs)

    world.service.call_verb = both
    captured = {}

    async def grab(tools) -> None:
        captured["token"] = tools.credential

    runner = make(
        runners,
        world,
        FakeAgent([Callback(grab), *scripted_reply("one")], tool_mode="remote", stateful=False),
        transcript_collection="transcript",
        store_deadline=timedelta(seconds=deadline),
    )
    process = world.fresh_process()
    other = make(runners, process, FakeAgent(scripted_reply("x")))
    loop = asyncio.get_running_loop()
    began = loop.time()
    stream = await start(runner, world)
    accepted_while_ending = False
    ending = asyncio.ensure_future(ended(stream))
    while not ending.done():
        if captured and runner._turns and next(iter(runner._turns.values())).over:
            try:
                await other.authenticate(captured["token"], aggregate=room_ref(process))
                accepted_while_ending = True
            except CredentialRefusedError:
                pass
        await asyncio.sleep(0.005)
    result = await ending
    elapsed = loop.time() - began
    assert result.error_code == "transcript_write_failed"
    assert 3 * deadline * 0.9 <= elapsed < 3 * deadline + 1.0, f"three store deadlines, not {elapsed:.2f}s"
    assert accepted_while_ending, "another process accepts the credential until the lock is released"
    assert await refusal_of(other, captured["token"], process) is RefusalReason.run_ended
    assert await refusal_of(runner, captured["token"], world) is RefusalReason.run_ended


# --- a tool call already past the credential check (#54) ------------------------------------------------------


async def test_a_tool_call_past_the_credential_check_may_still_write_after_the_end_is_recorded(world, runners):
    """The check is made once, when a call starts. A call that passed it keeps running (parallel tool calls
    outlive the agent's stream); its write lands after the run's end is on record, attributed to that run, and the
    next call with the same credential is refused. The contract states this window (section 3)."""
    gate = asyncio.Event()
    real = world.surface.execute
    captured: dict = {}

    async def slow_execute(claims, call):
        await gate.wait()
        return await real(claims, call)

    world.surface.execute = slow_execute

    class FiresAndFinishes:
        name = "parallel"
        stateful = True
        tool_mode: Literal["inline", "remote"] = "inline"

        async def run_turn(self, *, conversation_ref, turn, tools, transcript=()):
            captured["execute"] = tools.execute
            captured["call"] = asyncio.ensure_future(
                tools.execute(ToolCall(call_id="1", name="add_note", arguments={"title": "late"}))
            )
            await asyncio.sleep(0.02)  # the call has passed the credential check and waits in the surface
            yield Done(conversation_ref="c")

    stream = await start(make(runners, world, FiresAndFinishes()), world)
    assert (await ended(stream)).status == "completed"
    assert [r["status"] for r in await world.runs()] == ["completed"]
    assert (await world.state())["notes"] == []

    gate.set()
    assert not (await asyncio.wait_for(captured["call"], TIMEOUT)).is_error
    [note] = (await world.state())["notes"]
    frames = await world.service.history("room", world.room, SYSTEM, item_id=note["id"])
    assert frames[-1].actor.agent_run_id == stream.run_id, "the late write still names the run it belongs to"

    refused = await captured["execute"](ToolCall(call_id="2", name="add_note", arguments={"title": "after"}))
    assert refused.is_error and refused.content["error"]["code"] == "credential_refused"
    assert len((await world.state())["notes"]) == 1
