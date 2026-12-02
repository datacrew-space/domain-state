"""How the plugin ends a turn when the endpoint refuses, sends something unreadable, or keeps asking for tools
(issue #46). Each case ends with exactly one terminal event; none raises out of the plugin."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

import httpx
import pytest

from agent_kit.plugins.openai_compatible import ERROR_BODY_LIMIT, OpenAICompatibleAgent, OpenAICompatibleConfig
from agent_kit.port import AgentErrorCode, Done, ErrorEvent, InlineTools, ToolCall, ToolResult, TurnInput
from tests.agent_kit.fake_endpoint import BASE_URL, FakeEndpoint, Raw, sse, text_chunks, tool_chunks

TIMEOUT = 5


class Executor:
    def __init__(self) -> None:
        self.calls: list[ToolCall] = []

    async def __call__(self, call: ToolCall) -> ToolResult:
        self.calls.append(call)
        return ToolResult(content={"ok": True})


async def drain(endpoint: FakeEndpoint, executor: Executor | None = None, **settings) -> list:
    config = OpenAICompatibleConfig(base_url=BASE_URL, model="m", **settings)
    agent = OpenAICompatibleAgent(config, transport=endpoint.transport)
    tools = InlineTools(definitions=[], execute=executor or Executor())
    stream = agent.run_turn(conversation_ref=None, turn=TurnInput(text="hi"), tools=tools)

    async def collect() -> list:
        return [event async for event in stream]

    return await asyncio.wait_for(collect(), TIMEOUT)


def only_error(events: list) -> ErrorEvent:
    assert isinstance(events[-1], ErrorEvent)
    assert sum(isinstance(e, (ErrorEvent, Done)) for e in events) == 1, "one terminal event"
    return events[-1]


@pytest.mark.parametrize(
    ("status", "body", "code"),
    [
        (408, {}, AgentErrorCode.agent_unavailable),
        (425, {}, AgentErrorCode.agent_unavailable),
        (429, {"error": {"code": "rate_limit_exceeded"}}, AgentErrorCode.agent_unavailable),
        (500, {}, AgentErrorCode.agent_unavailable),
        (502, {}, AgentErrorCode.agent_unavailable),
        (400, {}, AgentErrorCode.agent_rejected),
        (401, {}, AgentErrorCode.agent_rejected),
        (403, {}, AgentErrorCode.agent_rejected),
        (404, {"error": {"message": "no such model"}}, AgentErrorCode.agent_rejected),
        (404, {"error": {"code": "conversation_not_found"}}, AgentErrorCode.conversation_not_found),
    ],
)
async def test_each_status_ends_the_turn_with_its_own_code(status, body, code):
    events = await drain(FakeEndpoint([httpx.Response(status, json=body)]))

    assert only_error(events).code is code


async def test_a_redirect_is_not_followed_so_the_key_never_goes_to_another_host():
    redirect = httpx.Response(307, headers={"location": "http://elsewhere.test/v1/chat/completions"})
    endpoint = FakeEndpoint([redirect, text_chunks("from the other host")])
    events = await drain(endpoint)

    assert [str(r.url) for r in endpoint.requests] == [f"{BASE_URL}/chat/completions"]
    assert isinstance(events[-1], ErrorEvent)


class _Endless(httpx.AsyncByteStream):
    """An error body of 1 KiB parts, counting how many the plugin pulled."""

    def __init__(self) -> None:
        self.pulled = 0

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for _ in range(2_000):
            self.pulled += 1
            yield b"x" * 1024

    async def aclose(self) -> None:
        return None


async def test_an_error_body_is_read_only_up_to_the_cap():
    body = _Endless()
    events = await drain(FakeEndpoint([httpx.Response(500, stream=body)]))

    assert only_error(events).code is AgentErrorCode.agent_unavailable
    assert body.pulled <= ERROR_BODY_LIMIT // 1024 + 1, "it stopped reading, it did not drain the whole body"


async def test_a_reply_cut_off_in_the_middle_of_a_tool_call_is_a_failure_and_the_tool_is_not_run():
    chunks = tool_chunks(("call-1", "lookup", {"query": "x" * 40}))
    chunks[-1]["choices"][0]["finish_reason"] = "length"
    executor = Executor()
    events = await drain(FakeEndpoint([chunks, text_chunks("never")]), executor)

    assert only_error(events).code is AgentErrorCode.agent_failed
    assert executor.calls == []


def delta_chunk(delta: dict, finish: str | None = None) -> dict:
    return {"choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}


def call_fragment(**fields) -> dict:
    return delta_chunk({"tool_calls": [{"function": {"name": "lookup"}, **fields}]})


@pytest.mark.parametrize(
    "stream",
    [
        pytest.param([delta_chunk({"content": ["not", "text"]}), delta_chunk({}, "stop")], id="content is a list"),
        pytest.param([delta_chunk({"content": {"a": 1}}), delta_chunk({}, "stop")], id="content is an object"),
        pytest.param(
            [call_fragment(index=0, id="a"), call_fragment(index="1", id="b"), delta_chunk({}, "tool_calls")],
            id="tool call indexes of mixed types",
        ),
        pytest.param([call_fragment(index=0, id=7), delta_chunk({}, "tool_calls")], id="tool call id is a number"),
        pytest.param(
            [delta_chunk({"tool_calls": [{"index": 0, "function": {"name": 5}}]}), delta_chunk({}, "tool_calls")],
            id="tool name is a number",
        ),
    ],
)
async def test_a_stream_of_the_wrong_shape_is_a_failed_turn_not_an_exception(stream):
    executor = Executor()
    events = await drain(FakeEndpoint([stream]), executor)

    assert only_error(events).code is AgentErrorCode.agent_failed
    assert executor.calls == []


async def test_a_stream_that_is_not_json_is_a_failed_turn():
    events = await drain(FakeEndpoint([Raw([sse("{not json")])]))

    assert only_error(events).code is AgentErrorCode.agent_failed


async def test_a_model_that_never_stops_asking_for_tools_stops_at_the_round_cap():
    """Bounded by an assertion: with no cap the endpoint's eleventh answer is text, and the turn would be `Done`."""
    ask = tool_chunks(("call-1", "lookup", {"query": "again"}))
    endpoint = FakeEndpoint([ask] * 10 + [text_chunks("finally")])
    executor = Executor()
    events = await drain(endpoint, executor, max_tool_rounds=4)

    assert only_error(events).code is AgentErrorCode.tool_loop_exceeded
    assert len(endpoint.requests) == 4
    assert len(executor.calls) == 4
