"""A fake OpenAI-compatible endpoint: chat-completions server-sent events over an httpx mock transport.

It records every request, so a test can assert what the plugin sent. Nothing here opens a socket or uses a key."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from typing import Any

import httpx

from agent_kit.port import AgentErrorCode
from agent_kit.testing import Scenario

BASE_URL = "http://endpoint.test/v1"
HUNG = object()
"""A response step: the endpoint accepts the request and then never sends a byte."""


@dataclass(frozen=True)
class Stall:
    """A response step: stream `chunks` (a start, then silence forever), as an endpoint that hangs mid-reply does."""

    chunks: Sequence[dict[str, Any]]


@dataclass(frozen=True)
class Slow:
    """A response step: stream `chunks` with `gap` seconds between them, finishing normally."""

    chunks: Sequence[dict[str, Any]]
    gap: float


@dataclass(frozen=True)
class Raw:
    """A response step: stream these exact byte parts with `gap` seconds between them. With `then_repeat`, send that
    part forever after them (an endpoint, or a proxy in front of one, that only ever sends comment lines)."""

    parts: Sequence[bytes]
    gap: float = 0.0
    then_repeat: bytes | None = None
    hang_after: bool = False


COMMENT = b": still working\n\n"


def sse(payload: dict[str, Any] | str) -> bytes:
    return b"data: " + (payload if isinstance(payload, str) else json.dumps(payload)).encode() + b"\n\n"


def text_chunks(text: str) -> list[dict[str, Any]]:
    """`text` as content deltas (split after each space, so reassembly is exact), then the stop chunk."""
    pieces = [p for p in text.replace(" ", " \0").split("\0") if p]
    chunks = [{"choices": [{"index": 0, "delta": {"content": piece}}]} for piece in pieces]
    return [*chunks, {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}]


def tool_chunks(*calls: tuple[str, str, dict[str, Any]], split: int = 3) -> list[dict[str, Any]]:
    """Tool calls as a streaming endpoint sends them: the id and name first, the arguments in fragments."""
    chunks: list[dict[str, Any]] = []
    for index, (call_id, name, arguments) in enumerate(calls):
        raw = json.dumps(arguments)
        step = max(1, len(raw) // split)
        fragments = [raw[i : i + step] for i in range(0, len(raw), step)]
        head = {"index": index, "id": call_id, "type": "function", "function": {"name": name, "arguments": ""}}
        chunks.append({"choices": [{"index": 0, "delta": {"tool_calls": [head]}}]})
        for fragment in fragments:
            tail = {"index": index, "function": {"arguments": fragment}}
            chunks.append({"choices": [{"index": 0, "delta": {"tool_calls": [tail]}}]})
    chunks.append({"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]})
    return chunks


class _Body(httpx.AsyncByteStream):
    def __init__(
        self, parts: Sequence[bytes], *, hang_after: bool = False, gap: float = 0.0, repeat: bytes | None = None
    ) -> None:
        self.parts = list(parts)
        self.hang_after = hang_after
        self.gap = gap
        self.repeat = repeat
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for part in self.parts:
            yield part
            await asyncio.sleep(self.gap)
        while self.repeat is not None:
            yield self.repeat
            await asyncio.sleep(self.gap)
        if self.hang_after:
            await asyncio.Event().wait()

    async def aclose(self) -> None:
        self.closed = True


@dataclass
class FakeEndpoint:
    """Answers each request from `steps` in order (the last repeats): a list of chunks to stream, an
    `httpx.Response` to return as it is, or `HUNG`. `requests` and `bodies` record what arrived."""

    steps: list[Any]
    requests: list[httpx.Request] = field(default_factory=list)
    bodies: list[dict[str, Any]] = field(default_factory=list)
    streams: list[_Body] = field(default_factory=list)

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    async def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        self.bodies.append(json.loads(request.content) if request.content else {})
        step = self.steps[min(len(self.requests), len(self.steps)) - 1]
        if step is HUNG:
            await asyncio.Event().wait()
        if isinstance(step, httpx.Response):
            return step
        if isinstance(step, Stall):
            body = _Body([sse(c) for c in step.chunks], hang_after=True)
        elif isinstance(step, Raw):
            body = _Body(step.parts, gap=step.gap, repeat=step.then_repeat, hang_after=step.hang_after)
        elif isinstance(step, Slow):
            body = _Body([*(sse(c) for c in step.chunks), sse("[DONE]")], gap=step.gap)
        else:
            body = _Body([*(sse(c) for c in step), sse("[DONE]")])
        self.streams.append(body)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=body)

    def everything_sent(self) -> str:
        """Every request as one string: method, url, headers and body."""
        return "\n".join(f"{r.method} {r.url}\n{dict(r.headers)}\n{r.content.decode()}" for r in self.requests)


def endpoint_for(scenario: Scenario) -> FakeEndpoint:
    """The fake backend a plugin factory is built against for the contract suite."""
    failure = scenario.failure
    if failure is AgentErrorCode.agent_unavailable:
        return FakeEndpoint([httpx.Response(503, json={"error": {"message": "overloaded"}})])
    if failure is AgentErrorCode.conversation_not_found:
        return FakeEndpoint([httpx.Response(404, json={"error": {"code": "conversation_not_found"}})])
    if failure is AgentErrorCode.agent_rejected:
        return FakeEndpoint([httpx.Response(401, json={"error": {"message": "bad key"}})])
    if failure is AgentErrorCode.tool_loop_exceeded:
        return FakeEndpoint([tool_chunks(("call-x", "lookup", {"query": "again"}))])
    if scenario.tool is not None:
        call = ("call-1", scenario.tool.name, scenario.tool.arguments)
        return FakeEndpoint([tool_chunks(call), text_chunks(scenario.reply)])
    return FakeEndpoint([text_chunks(scenario.reply)])
