"""The letta_channel plugin: wire request, error mapping, deadlines, cancellation and secrets (issue #47)."""

from __future__ import annotations

import asyncio
import json
import re

import httpx
import pytest
from pydantic import SecretStr

from agent_kit.plugins import AgentConfigError, load_agent
from agent_kit.plugins.letta_channel import LettaChannelAgent, RemoteToolsRequiredError
from agent_kit.port import (
    Agent,
    AgentErrorCode,
    Done,
    ErrorEvent,
    InlineTools,
    Keepalive,
    RemoteTools,
    ReplyDelta,
    ToolResult,
    TurnAction,
    TurnInput,
)
from tests.agent_kit.fake_endpoint import HUNG
from tests.agent_kit.letta_channel_fake import (
    BRIDGE_TOKEN,
    BRIDGE_URL,
    TOKEN_ENV,
    Channel,
    agent_for,
    frame,
    reply_frames,
    stream,
)

TIMEOUT = 5
CREDENTIAL = "ak1.turn-credential-payload.turn-credential-signature"  # pragma: allowlist secret
TOOLS = RemoteTools(endpoint="http://app.test/mcp/room/r1", credential=SecretStr(CREDENTIAL))


@pytest.fixture(autouse=True)
def bridge_token(monkeypatch):
    monkeypatch.setenv(TOKEN_ENV, BRIDGE_TOKEN)


async def drain(agent: LettaChannelAgent, *, ref: str | None = None, turn: TurnInput | None = None) -> list:
    events = agent.run_turn(conversation_ref=ref, turn=turn or TurnInput(text="hi"), tools=TOOLS)
    return await asyncio.wait_for(_collect(events), TIMEOUT)


async def _collect(events) -> list:
    return [event async for event in events]


def test_the_plugin_is_stateful_remote_and_discovered_by_entry_point():
    agent = load_agent(
        {"plugin": "letta_channel", "bridge_url": BRIDGE_URL, "bridge_token_env": TOKEN_ENV, "app_name": "demo"}
    )
    assert isinstance(agent, LettaChannelAgent) and isinstance(agent, Agent)
    assert (agent.name, agent.stateful, agent.tool_mode) == ("letta_channel", True, "remote")


@pytest.mark.parametrize(
    "settings",
    [
        {"bridge_url": BRIDGE_URL, "app_name": "demo"},
        {"bridge_url": BRIDGE_URL, "bridge_token_env": "not a name; it is a value 123", "app_name": "demo"},
        {"bridge_url": BRIDGE_URL, "bridge_token_env": TOKEN_ENV, "app_name": "has:colon"},
        {"bridge_url": BRIDGE_URL, "bridge_token_env": TOKEN_ENV, "app_name": "has.dot"},
    ],
)
def test_bad_settings_are_a_config_error_that_repeats_no_value(settings):
    with pytest.raises(AgentConfigError) as raised:
        load_agent({"plugin": "letta_channel", **settings})
    assert "not a name" not in str(raised.value)


async def test_the_request_carries_only_the_new_input_the_conversation_id_and_the_turn_credential():
    channel = Channel([stream(*reply_frames("ok"))])
    turn = TurnInput(text="what is new", actions=[TurnAction(name="pin_note", payload={"id": 1})])
    events = await drain(agent_for(channel, expires_in=900), ref="conv-7", turn=turn)

    [request] = channel.requests
    assert (request.method, str(request.url)) == ("POST", f"{BRIDGE_URL}/turn")
    assert request.headers["authorization"] == f"Bearer {BRIDGE_TOKEN}"
    body = json.loads(request.content)
    assert set(body) == {"chatId", "text", "toolEndpoint", "toolCredential", "expiresIn"}
    assert body["chatId"] == "demo.conv-7" and body["expiresIn"] == 900
    assert (body["toolEndpoint"], body["toolCredential"]) == (TOOLS.endpoint, CREDENTIAL)
    assert "what is new" in body["text"] and "pin_note" in body["text"]
    assert [e.conversation_ref for e in events if isinstance(e, Done)] == ["conv-7"]


async def test_a_transcript_is_never_resent_and_a_first_turn_mints_a_conversation_id():
    channel = Channel([stream(*reply_frames("ok"))])
    agent = agent_for(channel)
    events = [
        e
        async for e in agent.run_turn(
            conversation_ref=None,
            turn=TurnInput(text="hi"),
            tools=TOOLS,
            transcript=[],
        )
    ]
    ref = events[-1].conversation_ref
    assert ref.startswith("conv-") and json.loads(channel.requests[0].content)["chatId"] == f"demo.{ref}"


async def test_events_become_port_events_and_the_done_text_completes_a_short_stream():
    channel = Channel(
        [
            stream(
                frame("thinking", {"tool": "Bash"}),
                frame("keepalive", {}),
                frame("novel_event", {"x": 1}),
                frame("token", {"delta": "Hel"}),
                frame("done", {"text": "Hello"}),
                frame("token", {"delta": "after the end"}),
            )
        ]
    )
    events = await drain(agent_for(channel))
    assert [type(e) for e in events] == [Keepalive, Keepalive, ReplyDelta, ReplyDelta, Done]
    assert "".join(e.text for e in events if isinstance(e, ReplyDelta)) == "Hello"


@pytest.mark.parametrize(
    ("step", "code"),
    [
        (httpx.Response(401, text="sorry-secret-detail"), AgentErrorCode.agent_rejected),
        (httpx.Response(400, text="sorry-secret-detail"), AgentErrorCode.agent_rejected),
        (httpx.Response(409, json={"error": "sorry-secret-detail"}), AgentErrorCode.agent_unavailable),
        (httpx.Response(502, text="sorry-secret-detail"), AgentErrorCode.agent_unavailable),
        (httpx.Response(200, json={"text": "sorry-secret-detail"}), AgentErrorCode.agent_failed),
        (stream(frame("token", {"delta": "x"})), AgentErrorCode.agent_unavailable),
        (stream(b"event: token\ndata: sorry-secret-detail\n\n"), AgentErrorCode.agent_failed),
        (stream(frame("token", {"nope": "sorry-secret-detail"})), AgentErrorCode.agent_failed),
        (stream(frame("done", {"text": 5})), AgentErrorCode.agent_failed),
        (stream(frame("error", {"message": "sorry-secret-detail"})), AgentErrorCode.agent_failed),
        (stream(frame("error", {"message": "x", "code": "made_up"})), AgentErrorCode.agent_failed),
    ],
    ids=[
        "401",
        "400",
        "409-busy",
        "502",
        "json-reply",
        "no-done",
        "bad-json",
        "bad-field",
        "bad-done",
        "error",
        "code",
    ],
)
async def test_each_failure_ends_in_one_named_error_with_a_fixed_message(step, code):
    events = await drain(agent_for(Channel([step])))
    last = events[-1]
    assert isinstance(last, ErrorEvent) and last.code is code
    assert "sorry-secret-detail" not in repr(events)
    assert sum(isinstance(e, ErrorEvent | Done) for e in events) == 1


async def test_a_refused_connection_is_agent_unavailable_without_the_transport_error():
    class Refusing(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("connection refused to 10.1.2.3")

    config_agent = agent_for(Channel([]))
    agent = LettaChannelAgent(config_agent.config, transport=Refusing())
    events = await drain(agent)
    assert [(type(e), e.code) for e in events] == [(ErrorEvent, AgentErrorCode.agent_unavailable)]
    assert "10.1.2.3" not in repr(events)


async def test_an_unset_bridge_token_variable_is_refused_before_any_request(monkeypatch):
    monkeypatch.delenv(TOKEN_ENV)
    channel = Channel([stream(*reply_frames("ok"))])
    events = await drain(agent_for(channel))
    assert events[-1].code is AgentErrorCode.agent_rejected and channel.requests == []


@pytest.mark.parametrize("tools", ["inline", "no-endpoint"])
async def test_the_plugin_refuses_tools_it_cannot_use_before_any_request(tools):
    async def nothing(call) -> ToolResult:
        return ToolResult(content={})

    given = (
        InlineTools(definitions=[], execute=nothing)
        if tools == "inline"
        else RemoteTools(endpoint="", credential=SecretStr(CREDENTIAL))
    )
    channel = Channel([stream(*reply_frames("ok"))])
    with pytest.raises(RemoteToolsRequiredError):
        await _collect(agent_for(channel).run_turn(conversation_ref=None, turn=TurnInput(text="hi"), tools=given))
    assert channel.requests == []


async def test_every_request_carries_a_deadline_on_each_phase():
    channel = Channel([stream(*reply_frames("ok"))])
    await drain(agent_for(channel, connect_deadline=7, idle_deadline=11))
    timeout = channel.requests[0].extensions["timeout"]
    assert (timeout["connect"], timeout["write"], timeout["pool"], timeout["read"]) == (7, 7, 7, 11)


@pytest.mark.parametrize("hang", ["before the head", "mid stream"])
async def test_a_hung_bridge_ends_the_turn_as_unavailable(hang):
    step = HUNG if hang == "before the head" else stream(frame("token", {"delta": "Hal"}), hang_after=True)
    channel = Channel([step])
    events = await drain(agent_for(channel, connect_deadline=0.2, idle_deadline=0.2))
    assert events[-1].code is AgentErrorCode.agent_unavailable


async def test_keepalives_do_not_reset_the_idle_deadline_but_data_does():
    keepalives = stream(*[frame("keepalive", {})] * 40, gap=0.02)
    events = await drain(agent_for(Channel([keepalives]), idle_deadline=0.2))
    assert isinstance(events[-1], ErrorEvent) and events[-1].code is AgentErrorCode.agent_unavailable

    slow = stream(*reply_frames("one two three four five six"), gap=0.06)
    events = await drain(agent_for(Channel([slow]), idle_deadline=0.2))  # the turn is longer than the deadline
    assert isinstance(events[-1], Done)


async def test_closing_the_stream_closes_the_response():
    channel = Channel([stream(*reply_frames("a b c d e f"), gap=0.05)])
    agent = agent_for(channel)
    events = agent.run_turn(conversation_ref=None, turn=TurnInput(text="hi"), tools=TOOLS)
    await anext(events)
    await asyncio.wait_for(events.aclose(), 1)
    assert channel.streams[0].closed


async def test_neither_secret_is_in_the_repr_the_events_or_the_errors():
    agent = agent_for(Channel([stream(frame("error", {"message": "x"}))]))
    events = await drain(agent)
    dump = repr(agent) + repr(agent.config) + repr(events) + repr(TOOLS)
    assert CREDENTIAL not in dump and BRIDGE_TOKEN not in dump
    assert "signature" not in dump


def _letta_normalize_chat_target(channel: str, value: str) -> str:
    """Port of `normalizeChatTarget` from letta-code 0.34.72 `dist/gateway-core.js`."""
    trimmed = value.strip()
    if channel in ("signal", "microsoftteams"):
        return trimmed
    parts = [p for p in (part.strip() for part in trimmed.split(":")) if p]
    word = re.compile(r"^[a-z_-]+$", re.IGNORECASE)
    if len(parts) == 2 and word.match(parts[0]):
        return parts[1]
    if len(parts) == 3 and word.match(parts[0]) and word.match(parts[1]):
        return parts[2]
    return trimmed


@pytest.mark.parametrize("ref", ["conv-7", "conv-8f05c1d2a3b44e5f9a0b1c2d3e4f5a6b", None])
async def test_the_chat_key_survives_the_harness_chat_target_normalization(ref):
    channel = Channel([stream(*reply_frames("ok"))])
    events = await drain(agent_for(channel), ref=ref)

    chat_id = json.loads(channel.requests[0].content)["chatId"]
    assert ":" not in chat_id
    assert _letta_normalize_chat_target("telegram", chat_id) == chat_id
    assert chat_id == f"demo.{[e for e in events if isinstance(e, Done)][0].conversation_ref}"
