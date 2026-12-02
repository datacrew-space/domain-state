"""An endpoint that is streaming is alive, whatever it streams (issue #46, review of PR #57, B1).

The runner counts silence as "no agent event". Reply text is one sign of life; a tool call arriving in fragments,
reasoning-only deltas, usage chunks and SSE comment lines are others, and the plugin reports each as a `Keepalive`.
A stream that only ever sends comments still ends: the plugin's own idle deadline counts data, not comments."""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest

from agent_kit.http.router import _agent_event
from agent_kit.plugins.openai_compatible import OpenAICompatibleAgent, OpenAICompatibleConfig
from agent_kit.port import AgentErrorCode, Done, ErrorEvent, InlineTools, Keepalive, ReplyDelta, ToolResult, TurnInput
from agent_kit.turns import STALLED, TurnConfig, TurnEnvelope, TurnRunner
from tests.agent_kit.fake_endpoint import (
    BASE_URL,
    COMMENT,
    FakeEndpoint,
    Raw,
    Slow,
    sse,
    text_chunks,
    tool_chunks,
)
from tests.agent_kit.turn_domain import SYSTEM, NotesSurface
from tests.agent_kit.worlds import World

TIMEOUT = 5
HEARTBEAT = timedelta(milliseconds=200)
GAP = 0.06  # between chunks: three gaps fit in a heartbeat limit, a whole stream does not


async def nothing(call) -> ToolResult:
    return ToolResult(content={})


def agent_for(endpoint: FakeEndpoint, **settings) -> OpenAICompatibleAgent:
    settings = {"keepalive_interval": 0.05, **settings}
    config = OpenAICompatibleConfig(base_url=BASE_URL, model="m", **settings)
    return OpenAICompatibleAgent(config, transport=endpoint.transport)


async def drain(agent: OpenAICompatibleAgent) -> list:
    stream = agent.run_turn(
        conversation_ref=None, turn=TurnInput(text="hi"), tools=InlineTools(definitions=[], execute=nothing)
    )
    return await asyncio.wait_for(_collect(stream), TIMEOUT)


async def _collect(stream) -> list:
    return [event async for event in stream]


def runner_for(world: World, runners, agent: OpenAICompatibleAgent) -> TurnRunner:
    runner = TurnRunner(
        world.service,
        agent=agent,
        credentials=world.credentials,
        tools=NotesSurface(world.service),
        system_principal=SYSTEM,
        config=TurnConfig(heartbeat_limit=HEARTBEAT, transcript_collection="transcript"),
    )
    runners.append(runner)
    return runner


async def run(runner: TurnRunner, world: World, text: str = "hi"):
    stream = await runner.start("room", world.room, SYSTEM, TurnInput(text=text))
    events = [event async for event in stream]
    return events, await asyncio.wait_for(stream.wait(), TIMEOUT)


def slow_tool_call() -> Slow:
    """A 400 character argument in fragments of 40, one every GAP: about 0.6 s, three heartbeat limits."""
    chunks = tool_chunks(("call-1", "add_note", {"title": "t" * 400}), split=10)
    return Slow(chunks, gap=GAP)


def reasoning_chunks(parts: int) -> list[dict]:
    """A reasoning model thinking before it answers: deltas with no `content`, then a usage chunk with no choices."""
    thinking = [{"choices": [{"index": 0, "delta": {"reasoning_content": f"hmm {i}"}}]} for i in range(parts)]
    return [*thinking, {"choices": [], "usage": {"total_tokens": 9}}, *text_chunks("Answer")]


# --- through the runner, with a heartbeat limit shorter than the stream ---------------------------------------


async def test_a_long_tool_call_that_keeps_streaming_is_not_a_stalled_turn(world: World, runners):
    endpoint = FakeEndpoint([slow_tool_call(), text_chunks("Noted")])
    runner = runner_for(world, runners, agent_for(endpoint))

    events, ended = await run(runner, world)

    assert (ended.status, ended.error_code) == ("completed", None)
    assert any(isinstance(e, Keepalive) for e in events), "the fragments were reported as signs of life"
    assert len(endpoint.bodies) == 2, "the tool call was made and its result sent back"


async def test_a_model_that_reasons_for_longer_than_the_heartbeat_before_its_first_token_is_not_stalled(
    world: World, runners
):
    endpoint = FakeEndpoint([Slow(reasoning_chunks(parts=10), gap=GAP)])
    runner = runner_for(world, runners, agent_for(endpoint))

    events, ended = await run(runner, world)

    assert (ended.status, ended.error_code) == ("completed", None)
    assert "".join(e.text for e in events if isinstance(e, ReplyDelta)) == "Answer"


async def test_comment_lines_from_an_endpoint_that_is_still_working_keep_the_turn_alive(world: World, runners):
    parts = [COMMENT] * 8 + [sse(c) for c in text_chunks("Late")] + [sse("[DONE]")]
    runner = runner_for(world, runners, agent_for(FakeEndpoint([Raw(parts, gap=GAP)])))

    events, ended = await run(runner, world)

    assert (ended.status, ended.error_code) == ("completed", None)
    assert any(isinstance(e, Keepalive) for e in events)


async def test_an_endpoint_that_sends_only_comments_forever_still_ends_by_the_plugins_idle_deadline(
    world: World, runners
):
    endpoint = FakeEndpoint([Raw([], gap=0.02, then_repeat=COMMENT)])
    runner = runner_for(world, runners, agent_for(endpoint, idle_deadline=0.6))

    started = asyncio.get_running_loop().time()
    events, ended = await run(runner, world)

    assert (ended.status, ended.error_code) == ("failed", AgentErrorCode.agent_unavailable.value)
    assert [e.code for e in events if isinstance(e, ErrorEvent)] == [AgentErrorCode.agent_unavailable]
    assert asyncio.get_running_loop().time() - started < 3
    assert endpoint.streams[0].closed


async def test_a_hang_after_the_stream_started_is_still_stalled_by_the_runner(world: World, runners):
    """The other side: signs of life stop, so the heartbeat limit ends the turn, as before."""
    endpoint = FakeEndpoint([Raw([COMMENT, sse(reasoning_chunks(1)[0])], hang_after=True)])
    runner = runner_for(world, runners, agent_for(endpoint, idle_deadline=30))

    _, ended = await run(runner, world)

    assert (ended.status, ended.error_code) == ("failed", STALLED)


# --- the plugin on its own ---------------------------------------------------------------------------------------


async def test_a_comment_line_is_a_keepalive_and_a_data_chunk_with_no_text_is_one_too():
    stop = text_chunks("Hi")[-1]
    parts = [sse(text_chunks("Hi")[0]), COMMENT, sse(reasoning_chunks(1)[0]), sse(stop), sse("[DONE]")]
    events = await drain(agent_for(FakeEndpoint([Raw(parts, gap=0.06)])))  # each part arrives a gap after the last

    assert [type(e) for e in events] == [ReplyDelta, Keepalive, Keepalive, Keepalive, Done]


async def test_keepalives_are_spaced_by_the_keepalive_interval_not_sent_per_fragment():
    chunks = tool_chunks(("call-1", "add_note", {"title": "t" * 400}), split=40)
    quick = await drain(agent_for(FakeEndpoint([chunks, text_chunks("ok")]), keepalive_interval=30))

    assert not any(isinstance(e, Keepalive) for e in quick), "forty fragments in no time: nothing to report"


@pytest.mark.parametrize("silence", ["comments", "nothing"])
async def test_the_idle_deadline_counts_data_chunks_not_comment_lines(silence):
    first = [sse(reasoning_chunks(1)[0])]
    step = Raw(first, gap=0.02, then_repeat=COMMENT) if silence == "comments" else Raw(first, hang_after=True)
    events = await drain(agent_for(FakeEndpoint([step]), idle_deadline=0.3))

    assert isinstance(events[-1], ErrorEvent) and events[-1].code is AgentErrorCode.agent_unavailable


# --- the relay ----------------------------------------------------------------------------------------------------


async def test_keepalives_are_not_stored_in_the_transcript_and_the_next_turn_resends_only_the_reply(
    world: World, runners
):
    endpoint = FakeEndpoint([slow_tool_call(), text_chunks("Noted"), text_chunks("Fine")])
    runner = runner_for(world, runners, agent_for(endpoint))

    first, ended = await run(runner, world, "one")
    assert ended.status == "completed" and any(isinstance(e, Keepalive) for e in first)
    await run(runner, world, "two")

    resent = [(m["role"], m["content"]) for m in endpoint.bodies[2]["messages"]]
    assert resent == [("user", "one"), ("assistant", "Noted"), ("user", "two")]


async def test_a_keepalive_goes_to_subscribers_without_an_event_id(world: World, runners):
    endpoint = FakeEndpoint([slow_tool_call(), text_chunks("Noted")])
    runner = runner_for(world, runners, agent_for(endpoint))
    subscription = runner.subscribe("room", world.room)
    await run(runner, world)

    envelopes: list[TurnEnvelope] = []
    async for envelope in subscription:
        envelopes.append(envelope)
        if envelope.event.type == "turn_ended":
            break
    keepalives = [_agent_event(e) for e in envelopes if isinstance(e.event, Keepalive)]
    assert keepalives, "subscribers see them"
    assert all(chunk.startswith("event: keepalive\n") and "\nid:" not in chunk for chunk in keepalives)
