"""A minimal ASGI client for server-sent events, for tests.

`httpx.ASGITransport` returns a response only when the app has finished, so it cannot read a stream that stays
open. `SseConnection` drives the app directly: it sends the request, reads each event as the app writes it, can
hold the consumer back (`pause`) to model a slow reader, and disconnects as a browser would (`close`).
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import MutableMapping
from dataclasses import dataclass
from typing import Any, Self

Scope = MutableMapping[str, Any]


class SseError(Exception):
    """The app did not do what a stream client needs: no response start, or it failed."""


@dataclass(frozen=True)
class SseEvent:
    event: str
    id: str | None
    data: Any
    """The `data` field, parsed as JSON."""


_END = object()


def parse_event(block: str) -> SseEvent | None:
    """One event block (lines up to a blank line). None for a block that is only comments."""
    name, event_id, data = "message", None, []
    seen = False
    for line in block.split("\n"):
        if not line or line.startswith(":"):
            continue
        field, _, value = line.partition(":")
        value = value.removeprefix(" ")
        seen = True
        if field == "event":
            name = value
        elif field == "id":
            event_id = value
        elif field == "data":
            data.append(value)
    if not seen:
        return None
    return SseEvent(name, event_id, json.loads("\n".join(data)) if data else None)


class SseConnection:
    """`async with SseConnection(app, "/rooms/x/turns/events", headers={...}) as stream: await stream.next()`."""

    def __init__(
        self,
        app: Any,
        path: str,
        *,
        query: str = "",
        headers: dict[str, str] | None = None,
        timeout: float = 5.0,
    ) -> None:
        self._app = app
        self._scope: Scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode(),
            "query_string": query.encode(),
            "root_path": "",
            "headers": [
                (b"host", b"app.test"),
                *((k.lower().encode(), v.encode()) for k, v in (headers or {}).items()),
            ],
            "server": ("app.test", 80),
            "client": ("127.0.0.1", 1),
        }
        self.timeout = timeout
        self.status: int | None = None
        self.headers: dict[str, str] = {}
        self.body = b""
        """Every body byte received, for a response that is not a stream (an error envelope)."""
        self._events: asyncio.Queue[Any] = asyncio.Queue()
        self._started = asyncio.Event()
        self._disconnect = asyncio.Event()
        self._flowing = asyncio.Event()
        self._flowing.set()
        self._buffer = ""
        self._task: asyncio.Task[None] | None = None

    async def __aenter__(self) -> Self:
        self._task = asyncio.create_task(self._run())
        await asyncio.wait_for(self._started.wait(), self.timeout)
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.close()

    async def _run(self) -> None:
        try:
            await self._app(self._scope, self._receive, self._send)
        finally:
            self._started.set()
            self._events.put_nowait(_END)

    async def _receive(self) -> dict[str, Any]:
        await self._disconnect.wait()
        return {"type": "http.disconnect"}

    async def _send(self, message: dict[str, Any]) -> None:
        if message["type"] == "http.response.start":
            self.status = message["status"]
            self.headers = {k.decode().lower(): v.decode() for k, v in message.get("headers", [])}
            self._started.set()
            return
        if message["type"] != "http.response.body":
            return
        await self._flowing.wait()
        chunk = message.get("body", b"")
        self.body += chunk
        self._buffer += chunk.decode()
        while "\n\n" in self._buffer:
            block, self._buffer = self._buffer.split("\n\n", 1)
            event = parse_event(block) if self.is_stream else None
            if event is not None:
                self._events.put_nowait(event)
        if not message.get("more_body", False):
            self._events.put_nowait(_END)

    @property
    def is_stream(self) -> bool:
        return self.headers.get("content-type", "").startswith("text/event-stream")

    def pause(self) -> None:
        """Stop reading: the app's next write blocks until `resume`, like a client that has stopped consuming."""
        self._flowing.clear()

    def resume(self) -> None:
        self._flowing.set()

    async def next(self, timeout: float | None = None) -> SseEvent | None:
        """The next event, or None once the response has ended."""
        item = await asyncio.wait_for(self._events.get(), timeout or self.timeout)
        if item is _END:
            self._events.put_nowait(_END)
            return None
        return item

    async def until(self, event: str, *, timeout: float | None = None) -> list[SseEvent]:
        """Events up to and including the first named `event`. Raises `SseError` if the stream ends first."""
        seen: list[SseEvent] = []
        while True:
            item = await self.next(timeout)
            if item is None:
                raise SseError(f"the stream ended before {event!r}; saw {[e.event for e in seen]}")
            seen.append(item)
            if item.event == event:
                return seen

    async def collect(self, count: int, *, timeout: float | None = None) -> list[SseEvent]:
        out: list[SseEvent] = []
        for _ in range(count):
            item = await self.next(timeout)
            if item is None:
                break
            out.append(item)
        return out

    async def ended(self, timeout: float | None = None) -> bool:
        """Whether the response ends within `timeout`, discarding any events still arriving."""
        try:
            async with asyncio.timeout(timeout or self.timeout):
                while await self.next(timeout) is not None:
                    pass
        except TimeoutError:
            return False
        return True

    async def close(self) -> None:
        """Disconnect, as a client closing the tab, and wait for the app to finish."""
        self._disconnect.set()
        self._flowing.set()
        if self._task is not None:
            await asyncio.wait_for(self._task, self.timeout)
            self._task = None
