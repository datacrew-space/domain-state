"""The remote plugin: a turn run by an agent behind a channel bridge (contract section 9a).

The bridge is the shared seam of a channel harness: one `POST {bridge_url}/turn` per turn, answered as server-sent
events (`thinking`, `token`, `done`, `error`, `keepalive`). The agent behind it keeps its own memory and conversation
(`stateful = True`), so each request carries only this turn's new input and the caller's conversation id. It runs its
own tool loop and reaches the app over the app's MCP endpoint (`tool_mode = "remote"`), presenting the turn's
credential, which this plugin hands over in the request body and nowhere else.

Secrets. The bridge's bearer token is read from the environment variable the settings *name* (never a value in the
settings), at the start of each turn, and sent in one header. The turn's credential goes in the request body only.
Neither is held on the object, shown in its repr, logged, or put in an event or exception. Text the harness returns
(a reply is relayed as `ReplyDelta`; an `error` message, a status body, a malformed frame) never reaches an exception
or an error message: every failure carries a fixed message of this module's own.

Deadlines. The request and the wait for the response head are bounded by `connect_deadline`. Between data frames the
stream may be silent for at most `idle_deadline`; the bridge's own `keepalive` frames and SSE comments show the
connection is open but do not reset it (the bridge's keepalive deliberately does not reset its own idle clock either).
Keep `idle_deadline` above the bridge's idle timeout, so the bridge's own `error` arrives before this clock fires.
There is no clock on the whole turn.

Cancellation. Closing the event stream (the runner does so on the turn's end, and on `aclose`) closes the HTTP
response. The bridge treats the caller hanging up as the end of that chat's pending turn and frees the chat.
"""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import aclosing
from dataclasses import dataclass
from typing import Any, Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from agent_kit.plugins.registry import AgentConfigError
from agent_kit.port import (
    AgentErrorCode,
    AgentEvent,
    Done,
    ErrorEvent,
    Keepalive,
    RemoteTools,
    ReplyDelta,
    ToolAccess,
    TranscriptEntry,
    TurnInput,
    render_input,
)

NAME = "letta_channel"
MAX_FRAME_BYTES = 1_048_576
"""A frame larger than this is malformed: it bounds what one bad peer can make this process hold."""

_MESSAGES = {
    AgentErrorCode.agent_unavailable: "the channel bridge is unavailable",
    AgentErrorCode.conversation_not_found: "the channel bridge does not know this conversation",
    AgentErrorCode.agent_rejected: "the channel bridge refused the request",
    AgentErrorCode.tool_loop_exceeded: "the agent kept asking for tools",
    AgentErrorCode.agent_failed: "the channel bridge reported a failure",
}


class RemoteToolsRequiredError(TypeError):
    """The plugin was given inline tools, or remote tools with no endpoint. It cannot run a tool loop of the app's
    own, and an agent behind a bridge has no tools without the app's MCP endpoint."""


class LettaChannelConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    bridge_url: str = Field(min_length=1)
    """The bridge's base, for example `http://bridge.internal:8787`; `/turn` is appended."""
    bridge_token_env: str = Field(min_length=1, pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")
    """The NAME of the environment variable holding the bridge's bearer token. A token value here is rejected."""
    app_name: str = Field(min_length=1, pattern=r"^[A-Za-z0-9_-]+$")
    """The app's name: the chat id sent is `<app_name>.<conversation id>`, which keeps two apps' chats apart. No `.` or `:` in it."""
    expires_in: int = Field(default=1800, gt=0)
    """Seconds the harness may keep the turn's credential (`expiresIn`). Keep it at or below the runner's
    `credential_ttl`: the credential is refused at the end of the run whatever this says."""
    connect_deadline: float = Field(default=30.0, gt=0)
    """Seconds to send the request and receive the response head."""
    idle_deadline: float = Field(default=330.0, gt=0)
    """Seconds without a data frame before giving up; above the bridge's own 300 s idle timeout."""


class _ChannelError(Exception):
    """A failure that becomes the turn's `ErrorEvent`. Its message is fixed by this module."""

    def __init__(self, code: AgentErrorCode) -> None:
        super().__init__(_MESSAGES[code])
        self.code = code


@dataclass
class _Reply:
    streamed: str = ""
    finished: bool = False


def _status_error(status: int) -> _ChannelError:
    if status == 409 or status in (408, 425, 429) or status >= 500:
        return _ChannelError(AgentErrorCode.agent_unavailable)
    if 400 <= status < 500 or 300 <= status < 400:
        return _ChannelError(AgentErrorCode.agent_rejected)
    return _ChannelError(AgentErrorCode.agent_failed)


def _frame_data(data: str) -> dict[str, Any]:
    try:
        parsed = json.loads(data)
    except json.JSONDecodeError:
        raise _ChannelError(AgentErrorCode.agent_failed) from None
    if not isinstance(parsed, dict):
        raise _ChannelError(AgentErrorCode.agent_failed)
    return parsed


def _text_field(data: dict[str, Any], key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str):
        raise _ChannelError(AgentErrorCode.agent_failed)
    return value


def _error_code(data: dict[str, Any]) -> AgentErrorCode:
    """The seam's `error` frame carries only a message. A bridge may add `code`; only a name from the port's closed set
    is honoured, anything else is `agent_failed`."""
    try:
        return AgentErrorCode(data.get("code"))
    except ValueError:
        return AgentErrorCode.agent_failed


class LettaChannelAgent:
    """Implements the `Agent` port for a channel bridge: stateful, remote tools."""

    name = NAME
    stateful = True
    tool_mode: Literal["inline", "remote"] = "remote"

    def __init__(self, config: LettaChannelConfig, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.config = config
        self._transport = transport

    def __repr__(self) -> str:
        return f"LettaChannelAgent(bridge_url={self.config.bridge_url!r}, app_name={self.config.app_name!r})"

    async def run_turn(
        self,
        *,
        conversation_ref: str | None,
        turn: TurnInput,
        tools: ToolAccess,
        transcript: Sequence[TranscriptEntry] = (),
    ) -> AsyncIterator[AgentEvent]:
        if not isinstance(tools, RemoteTools) or not tools.endpoint:
            raise RemoteToolsRequiredError("the letta_channel plugin needs remote tools with the app's MCP endpoint")
        ref = conversation_ref or f"conv-{uuid.uuid4().hex}"
        token = os.environ.get(self.config.bridge_token_env)
        if not token:
            yield ErrorEvent(code=AgentErrorCode.agent_rejected, message=_MESSAGES[AgentErrorCode.agent_rejected])
            return
        body = {
            # No colon: letta-code 0.34.72 `normalizeChatTarget` strips a `word:` prefix off the agent's chat_id.
            "chatId": f"{self.config.app_name}.{ref}",
            "text": render_input(turn),
            "toolEndpoint": tools.endpoint,
            "toolCredential": tools.credential.get_secret_value(),
            "expiresIn": self.config.expires_in,
        }
        headers = {"Authorization": f"Bearer {token}", "Accept": "text/event-stream"}
        timeout = httpx.Timeout(
            connect=self.config.connect_deadline,
            write=self.config.connect_deadline,
            pool=self.config.connect_deadline,
            read=self.config.idle_deadline,
        )
        reply = _Reply()
        async with httpx.AsyncClient(
            transport=self._transport, headers=headers, timeout=timeout, follow_redirects=False
        ) as client:
            try:
                async with aclosing(self._stream(client, body, ref, reply)) as events:
                    async for event in events:
                        yield event
            except _ChannelError as failure:
                yield ErrorEvent(code=failure.code, message=str(failure))
                return
        if not reply.finished:
            yield ErrorEvent(code=AgentErrorCode.agent_unavailable, message="the channel bridge ended without a reply")

    async def _stream(
        self, client: httpx.AsyncClient, body: dict[str, Any], ref: str, reply: _Reply
    ) -> AsyncIterator[AgentEvent]:
        request = client.build_request("POST", self.config.bridge_url.rstrip("/") + "/turn", json=body)
        try:
            async with asyncio.timeout(self.config.connect_deadline):
                response = await client.send(request, stream=True)
        except TimeoutError:
            raise _ChannelError(AgentErrorCode.agent_unavailable) from None
        except httpx.TransportError:
            raise _ChannelError(AgentErrorCode.agent_unavailable) from None
        try:
            if response.status_code != 200:
                raise _status_error(response.status_code)
            if "text/event-stream" not in response.headers.get("content-type", ""):
                raise _ChannelError(AgentErrorCode.agent_failed)
            async with aclosing(self._frames(response, ref, reply)) as events:
                async for event in events:
                    yield event
        finally:
            await response.aclose()

    async def _frames(self, response: httpx.Response, ref: str, reply: _Reply) -> AsyncIterator[AgentEvent]:
        lines = response.aiter_lines()
        loop = asyncio.get_running_loop()
        last_data = loop.time()
        name, data = "message", []
        while True:
            try:
                async with asyncio.timeout(max(last_data + self.config.idle_deadline - loop.time(), 0)):
                    line = await anext(lines, None)
            except TimeoutError:
                raise _ChannelError(AgentErrorCode.agent_unavailable) from None
            except httpx.TransportError:
                raise _ChannelError(AgentErrorCode.agent_unavailable) from None
            if line is None:
                return
            if len(line) > MAX_FRAME_BYTES:
                raise _ChannelError(AgentErrorCode.agent_failed)
            if line:
                if line.startswith(":"):
                    yield Keepalive()
                    continue
                field_name, _, value = line.partition(":")
                value = value.removeprefix(" ")
                if field_name == "event":
                    name = value
                elif field_name == "data":
                    data.append(value)
                continue
            frame_name, frame_data, name, data = name, data, "message", []
            if not frame_data and frame_name == "message":
                continue
            if frame_name != "keepalive":
                last_data = loop.time()
            for event in self._event(frame_name, "\n".join(frame_data), ref, reply):
                yield event
            if reply.finished:
                return

    @staticmethod
    def _event(name: str, data: str, ref: str, reply: _Reply) -> list[AgentEvent]:
        """The port events one frame stands for. An event name this plugin does not know is ignored."""
        if name == "keepalive":
            return [Keepalive()]
        if name == "thinking":
            _text_field(_frame_data(data), "tool")
            return [Keepalive()]  # the seam names a tool but never its outcome: a sign of life, not a tool call
        if name == "token":
            delta = _text_field(_frame_data(data), "delta")
            if not delta:
                return []
            reply.streamed += delta
            return [ReplyDelta(text=delta)]
        if name == "error":
            code = _error_code(_frame_data(data))
            reply.finished = True
            return [ErrorEvent(code=code, message=_MESSAGES[code])]
        if name == "done":
            full = _text_field(_frame_data(data), "text")
            reply.finished = True
            events: list[AgentEvent] = []
            if full.startswith(reply.streamed) and full[len(reply.streamed) :]:
                events.append(ReplyDelta(text=full[len(reply.streamed) :]))
            events.append(Done(conversation_ref=ref))
            return events
        return []


def build(settings: Mapping[str, Any]) -> LettaChannelAgent:
    """The entry point (`agent_kit.agents`): the plugin from plain settings, as configuration supplies them."""
    try:
        config = LettaChannelConfig.model_validate(dict(settings))
    except ValidationError as err:
        problems = "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['type']}" for e in err.errors())
        raise AgentConfigError(f"the letta_channel settings are invalid ({problems})") from None
    return LettaChannelAgent(config)
