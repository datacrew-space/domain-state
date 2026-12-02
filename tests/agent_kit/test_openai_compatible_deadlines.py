"""Every call to the endpoint carries a deadline; a hung endpoint ends the turn, and nothing times the whole turn
(issue #46)."""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest

from agent_kit.plugins.openai_compatible import OpenAICompatibleAgent, OpenAICompatibleConfig
from agent_kit.port import AgentErrorCode, Done, ErrorEvent, InlineTools, ReplyDelta, ToolResult, TurnInput
from agent_kit.turns import STALLED, TurnConfig, TurnRunner
from tests.agent_kit.fake_endpoint import BASE_URL, HUNG, FakeEndpoint, Slow, Stall, text_chunks
from tests.agent_kit.turn_domain import SYSTEM, NotesSurface
from tests.agent_kit.worlds import World

TIMEOUT = 5


async def nothing(call) -> ToolResult:
    return ToolResult(content={})


def agent_for(endpoint: FakeEndpoint, **settings) -> OpenAICompatibleAgent:
    config = OpenAICompatibleConfig(base_url=BASE_URL, model="m", **settings)
    return OpenAICompatibleAgent(config, transport=endpoint.transport)


async def drain(agent: OpenAICompatibleAgent) -> list:
    stream = agent.run_turn(
        conversation_ref=None, turn=TurnInput(text="hi"), tools=InlineTools(definitions=[], execute=nothing)
    )
    return await asyncio.wait_for(_collect(stream), TIMEOUT)


async def _collect(stream) -> list:
    return [event async for event in stream]


async def test_every_request_carries_a_deadline_on_each_phase():
    endpoint = FakeEndpoint([text_chunks("ok")])
    await drain(agent_for(endpoint, connect_deadline=7, idle_deadline=11))

    timeout = endpoint.requests[0].extensions["timeout"]
    assert timeout == {"connect": 7, "write": 7, "pool": 7, "read": 11}


async def test_an_endpoint_that_never_answers_is_an_unavailable_error_after_the_connect_deadline():
    events = await drain(agent_for(FakeEndpoint([HUNG]), connect_deadline=0.05))

    assert [type(e) for e in events] == [ErrorEvent]
    assert events[0].code is AgentErrorCode.agent_unavailable


async def test_an_endpoint_that_goes_quiet_mid_reply_is_an_unavailable_error_after_the_idle_deadline():
    endpoint = FakeEndpoint([Stall(text_chunks("Half a repl")[:2])])
    events = await drain(agent_for(endpoint, idle_deadline=0.05))

    assert [type(e) for e in events] == [ReplyDelta, ReplyDelta, ErrorEvent]
    assert events[-1].code is AgentErrorCode.agent_unavailable
    assert endpoint.streams[0].closed, "the response is closed, not left open"


async def test_a_long_reply_that_keeps_streaming_is_never_cut_by_a_whole_turn_clock():
    chunks = text_chunks("one two three four five six seven eight")
    endpoint = FakeEndpoint([Slow(chunks, gap=0.04)])
    events = await drain(agent_for(endpoint, idle_deadline=0.2))  # the reply takes ~0.36s, longer than the deadline

    assert isinstance(events[-1], Done)
    assert "".join(e.text for e in events if isinstance(e, ReplyDelta)) == "one two three four five six seven eight"


async def test_a_stream_that_ends_without_finishing_is_an_error_not_a_done():
    endpoint = FakeEndpoint([text_chunks("cut")[:-1]])
    events = await drain(agent_for(endpoint))

    assert isinstance(events[-1], ErrorEvent) and events[-1].code is AgentErrorCode.agent_unavailable


@pytest.mark.parametrize("hang", ["before the first byte", "mid reply"])
async def test_a_hung_endpoint_ends_the_turn_as_stalled_by_the_runners_heartbeat(world: World, runners, hang):
    step = HUNG if hang == "before the first byte" else Stall(text_chunks("Half a repl")[:1])
    endpoint = FakeEndpoint([step, text_chunks("Back")])
    agent = agent_for(endpoint, connect_deadline=30, idle_deadline=30)  # the plugin's own deadlines are far off
    runner = TurnRunner(
        world.service,
        agent=agent,
        credentials=world.credentials,
        tools=NotesSurface(world.service),
        system_principal=SYSTEM,
        config=TurnConfig(heartbeat_limit=timedelta(milliseconds=150), transcript_collection="transcript"),
    )
    runners.append(runner)

    started = asyncio.get_running_loop().time()
    stream = await runner.start("room", world.room, SYSTEM, TurnInput(text="hi"))
    ended = await asyncio.wait_for(stream.wait(), TIMEOUT)

    assert (ended.status, ended.error_code) == ("failed", STALLED)
    assert asyncio.get_running_loop().time() - started < 3, "ended by the heartbeat, not by the 30 second deadlines"
    [run] = await world.runs()
    assert (run["status"], run["error_code"]) == ("failed", STALLED)
    again = await runner.start("room", world.room, SYSTEM, TurnInput(text="retry"))
    assert (await asyncio.wait_for(again.wait(), TIMEOUT)).status == "completed", "the lock was freed"
