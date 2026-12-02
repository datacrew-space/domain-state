"""The inline plugin: a full turn against any OpenAI-compatible chat-completions endpoint (contract section 9).

The app runs the tool loop. The plugin sends the conversation and the tool definitions, streams the reply, and
for each tool call the model asks for it calls `InlineTools.execute`, which holds the turn's credential and acts
under it. The credential never reaches this module: the port hands over definitions and an executor only, and a
plugin given remote tools refuses them instead of sending the credential anywhere.

The endpoint is stateless, so the plugin is too (`stateful = False`): the turn module resends the transcript.
The only secret this module holds is the endpoint's own API key, which it sends in one header and nowhere else.

Deadlines. Every call carries one: the wait for the response to begin (`connect_deadline`) and the silence
between two data chunks of the stream (`idle_deadline`). There is no clock on the whole turn, so a stream that keeps
producing is never cut. Reply text is a sign of life to the runner; so is a `Keepalive`, which the plugin sends,
at most every `keepalive_interval`, while data chunks with no reply text arrive (a tool call in fragments, reasoning,
usage) and while SSE comment lines arrive. Comment lines show the connection is open, not that the model is
producing, so they keep the runner's heartbeat alive but do not reset `idle_deadline`: an endpoint that only ever
sends comments ends as a named error after `idle_deadline`. An endpoint that accepts the request and then goes
quiet ends the turn: as a named error after `idle_deadline`, or as a stalled turn sooner when the runner's
`heartbeat_limit` is shorter, which is the usual wiring.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError

from agent_kit.plugins.registry import AgentConfigError
from agent_kit.port import (
    AgentErrorCode,
    AgentEvent,
    Done,
    ErrorEvent,
    InlineTools,
    Keepalive,
    ReplyDelta,
    ToolAccess,
    ToolCall,
    ToolDefinition,
    ToolFinished,
    ToolResult,
    ToolStarted,
    TranscriptEntry,
    TurnInput,
    render_input,
)

NAME = "openai_compatible"
ERROR_BODY_LIMIT = 65_536


class InlineToolsRequiredError(TypeError):
    """The plugin was given remote tools. It runs the tool loop itself and would have to send the turn's credential
    to the endpoint to honour them, which it never does."""


class OpenAICompatibleConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    base_url: str = Field(min_length=1)
    """The endpoint's base, for example `https://api.example.com/v1`; `/chat/completions` is appended."""
    model: str = Field(min_length=1)
    api_key: SecretStr | None = None
    """The endpoint's own key, sent as a bearer token. Never the turn's credential."""
    system_prompt: str | None = None
    connect_deadline: float = Field(default=30.0, gt=0)
    """Seconds to send the request and receive the response head."""
    idle_deadline: float = Field(default=300.0, gt=0)
    """Seconds of silence from the endpoint, while connecting or between stream chunks, before giving up."""
    keepalive_interval: float = Field(default=5.0, gt=0)
    """Seconds between the `Keepalive` events that report a stream that is alive but has no reply text to show
    (tool-call fragments, reasoning, usage chunks, comment lines). Keep it well under the runner's `heartbeat_limit`."""
    max_tool_rounds: int = Field(default=12, ge=1)
    """Requests one turn may make before it ends as `tool_loop_exceeded`."""


class _EndpointError(Exception):
    """An endpoint failure that becomes the turn's `ErrorEvent`. The message names no prompt, reply or key."""

    def __init__(self, code: AgentErrorCode, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass
class _PendingCall:
    call_id: str = ""
    name: str = ""
    arguments: str = ""


@dataclass
class _Round:
    """What one streamed response held: its text and the tool calls, by the index the endpoint gave them."""

    text: str = ""
    calls: dict[int, _PendingCall] = field(default_factory=dict)
    finish_reason: str | None = None


def _status_error(response: httpx.Response, body: bytes) -> _EndpointError:
    status = response.status_code
    code: object = None
    try:
        parsed = json.loads(body)
        error = parsed.get("error") if isinstance(parsed, dict) else None
        code = error.get("code") if isinstance(error, dict) else None
    except (json.JSONDecodeError, UnicodeDecodeError):
        code = None
    if status == 404 and code == AgentErrorCode.conversation_not_found.value:
        return _EndpointError(AgentErrorCode.conversation_not_found, "the endpoint does not know this conversation")
    if status in (408, 425, 429) or status >= 500:
        return _EndpointError(AgentErrorCode.agent_unavailable, f"the endpoint answered {status}")
    return _EndpointError(AgentErrorCode.agent_rejected, f"the endpoint refused the request with {status}")


def _tool_spec(definition: ToolDefinition) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": definition.name,
            "description": definition.description,
            "parameters": definition.parameters,
        },
    }


class OpenAICompatibleAgent:
    """Implements the `Agent` port for an OpenAI-compatible endpoint, inline tools, stateless."""

    name = NAME
    stateful = False
    tool_mode: Literal["inline", "remote"] = "inline"

    def __init__(self, config: OpenAICompatibleConfig, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.config = config
        self._transport = transport

    def __repr__(self) -> str:
        return f"OpenAICompatibleAgent(base_url={self.config.base_url!r}, model={self.config.model!r})"

    async def run_turn(
        self,
        *,
        conversation_ref: str | None,
        turn: TurnInput,
        tools: ToolAccess,
        transcript: Sequence[TranscriptEntry] = (),
    ) -> AsyncIterator[AgentEvent]:
        if not isinstance(tools, InlineTools):
            raise InlineToolsRequiredError(
                "the openai_compatible plugin runs the tool loop itself: it takes inline tools"
            )
        ref = conversation_ref or f"conv-{uuid.uuid4().hex}"
        messages = self._opening_messages(transcript, turn)
        specs = [_tool_spec(d) for d in tools.definitions]
        headers = {"Authorization": f"Bearer {self.config.api_key.get_secret_value()}"} if self.config.api_key else {}
        timeout = httpx.Timeout(
            connect=self.config.connect_deadline,
            write=self.config.connect_deadline,
            pool=self.config.connect_deadline,
            read=self.config.idle_deadline,
        )
        async with httpx.AsyncClient(
            transport=self._transport, headers=headers, timeout=timeout, follow_redirects=False
        ) as client:
            for _ in range(self.config.max_tool_rounds):
                round_ = _Round()
                try:
                    async for event in self._stream_round(client, messages, specs, round_):
                        yield event
                    calls = self._finished_calls(round_)
                except _EndpointError as failure:
                    yield ErrorEvent(code=failure.code, message=str(failure))
                    return
                if not calls:
                    yield Done(conversation_ref=ref)
                    return
                messages.append(self._assistant_message(round_.text, calls))
                for call in calls:
                    yield ToolStarted(call_id=call.call_id, name=call.name)
                    result = await self._run_tool(tools, call)
                    yield ToolFinished(
                        call_id=call.call_id, name=call.name, status="error" if result.is_error else "ok"
                    )
                    messages.append(
                        {"role": "tool", "tool_call_id": call.call_id, "content": json.dumps(result.content)}
                    )
        yield ErrorEvent(code=AgentErrorCode.tool_loop_exceeded, message="the model kept asking for tools")

    # --- one request -------------------------------------------------------------------------------

    def _opening_messages(self, transcript: Sequence[TranscriptEntry], turn: TurnInput) -> list[dict[str, Any]]:
        messages: list[dict[str, Any]] = []
        if self.config.system_prompt:
            messages.append({"role": "system", "content": self.config.system_prompt})
        messages += [{"role": entry.role, "content": entry.text} for entry in transcript]
        messages.append({"role": "user", "content": render_input(turn)})
        return messages

    async def _stream_round(
        self, client: httpx.AsyncClient, messages: list[dict[str, Any]], specs: list[dict[str, Any]], into: _Round
    ) -> AsyncIterator[ReplyDelta | Keepalive]:
        """Send the conversation and relay the response. Yields reply text as it arrives, and a `Keepalive` while the
        stream is alive but has no text to show; fills `into`."""
        payload: dict[str, Any] = {"model": self.config.model, "messages": messages, "stream": True}
        if specs:
            payload["tools"] = specs
        request = client.build_request("POST", self.config.base_url.rstrip("/") + "/chat/completions", json=payload)
        try:
            async with asyncio.timeout(self.config.connect_deadline):
                response = await client.send(request, stream=True)
        except TimeoutError:
            raise _EndpointError(AgentErrorCode.agent_unavailable, "the endpoint did not answer in time") from None
        except httpx.TransportError as err:
            raise _EndpointError(
                AgentErrorCode.agent_unavailable, f"the endpoint could not be reached ({type(err).__name__})"
            ) from None
        try:
            if response.status_code >= 400:
                raise _status_error(response, await self._read_error_body(response))
            lines = response.aiter_lines()
            loop = asyncio.get_running_loop()
            last_data = last_sign = loop.time()
            while True:
                try:
                    async with asyncio.timeout(self._until_idle(last_data, loop.time())):
                        line = await anext(lines, None)
                except TimeoutError:
                    raise _EndpointError(
                        AgentErrorCode.agent_unavailable, "the endpoint went quiet before the reply was complete"
                    ) from None
                except httpx.TransportError as err:
                    raise _EndpointError(
                        AgentErrorCode.agent_unavailable, f"the stream broke ({type(err).__name__})"
                    ) from None
                if line is None or line.strip() == "data: [DONE]":
                    break
                if line.startswith("data:"):
                    last_data = loop.time()
                    text = self._absorb(line.removeprefix("data:").strip(), into)
                    if text:
                        yield ReplyDelta(text=text)
                        last_sign = loop.time()
                        continue
                elif not line.startswith(":"):
                    continue  # a field this plugin does not use (event, id, retry) or a blank line
                if loop.time() - last_sign >= self.config.keepalive_interval:
                    yield Keepalive()
                    last_sign = loop.time()
        finally:
            await response.aclose()
        if into.finish_reason is None:
            raise _EndpointError(AgentErrorCode.agent_unavailable, "the stream ended before the reply was complete")

    def _until_idle(self, last_data: float, now: float) -> float:
        """Seconds left before `idle_deadline` of silence since the last data chunk; comment lines do not count."""
        return max(last_data + self.config.idle_deadline - now, 0)

    async def _read_error_body(self, response: httpx.Response) -> bytes:
        body = b""
        try:
            async with asyncio.timeout(self.config.idle_deadline):
                async for part in response.aiter_bytes():
                    body += part
                    if len(body) >= ERROR_BODY_LIMIT:
                        break
        except (TimeoutError, httpx.TransportError):
            return b""
        return body

    @staticmethod
    def _absorb(data: str, into: _Round) -> str:
        """Fold one chunk into `into`; returns the reply text it carried."""
        try:
            chunk = json.loads(data)
            choices = chunk["choices"]
            if not choices:
                return ""  # a usage chunk
            choice = choices[0]
            delta = choice["delta"]
            for fragment in delta.get("tool_calls") or ():
                index = fragment["index"]
                if not isinstance(index, int):
                    raise TypeError("a tool call index is an integer")
                pending = into.calls.setdefault(index, _PendingCall())
                call_id = fragment.get("id")
                if call_id is not None and not isinstance(call_id, str):
                    raise TypeError("a tool call id is a string")
                pending.call_id = call_id or pending.call_id
                function = fragment.get("function") or {}
                pending.name += function.get("name") or ""
                pending.arguments += function.get("arguments") or ""
            into.finish_reason = choice.get("finish_reason") or into.finish_reason
            text = delta.get("content") or ""
            into.text += text
        except (json.JSONDecodeError, KeyError, IndexError, TypeError, AttributeError):
            raise _EndpointError(
                AgentErrorCode.agent_failed, "the endpoint sent a stream this plugin cannot read"
            ) from None
        return text

    @staticmethod
    def _finished_calls(round_: _Round) -> list[_PendingCall]:
        calls = [round_.calls[index] for index in sorted(round_.calls)]
        if calls and round_.finish_reason == "length":
            raise _EndpointError(AgentErrorCode.agent_failed, "the reply was cut off in the middle of a tool call")
        for index, call in enumerate(calls):
            call.call_id = call.call_id or f"call-{uuid.uuid4().hex[:12]}-{index}"
            if not call.name:
                raise _EndpointError(AgentErrorCode.agent_failed, "the endpoint asked for a tool with no name")
        return calls

    @staticmethod
    def _assistant_message(text: str, calls: list[_PendingCall]) -> dict[str, Any]:
        return {
            "role": "assistant",
            "content": text or None,
            "tool_calls": [
                {"id": c.call_id, "type": "function", "function": {"name": c.name, "arguments": c.arguments or "{}"}}
                for c in calls
            ],
        }

    @staticmethod
    async def _run_tool(tools: InlineTools, call: _PendingCall) -> ToolResult:
        try:
            arguments = json.loads(call.arguments) if call.arguments else {}
        except json.JSONDecodeError:
            arguments = None
        if not isinstance(arguments, dict):
            return ToolResult(
                content={"error": {"code": "invalid_arguments", "message": "the arguments were not a JSON object"}},
                is_error=True,
            )
        return await tools.execute(ToolCall(call_id=call.call_id, name=call.name, arguments=arguments))


def build(settings: Mapping[str, Any]) -> OpenAICompatibleAgent:
    """The entry point (`agent_kit.agents`): the plugin from plain settings, as configuration supplies them."""
    try:
        config = OpenAICompatibleConfig.model_validate(dict(settings))
    except ValidationError as err:
        problems = "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['type']}" for e in err.errors())
        raise AgentConfigError(f"the openai_compatible settings are invalid ({problems})") from None
    return OpenAICompatibleAgent(config)
