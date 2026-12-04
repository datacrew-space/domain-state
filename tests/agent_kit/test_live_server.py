"""The turn routes against a real uvicorn server over real sockets (issue #44, contract section 6).

Everything else in `tests/agent_kit` drives the apps in process. These tests prove the same behaviour over the wire:
framing, headers, a disconnecting client and the uniform 401. The servers run as tasks on the test's own event loop
(the fake clock, the stores and the runner are loop-bound), bound to 127.0.0.1 on a port the OS picks, so there is no
fixed port, no thread to leak and nothing to wait for at startup: the socket is listening before the server starts.

Not covered here: a slow consumer being dropped. Over a real socket the kernel buffers absorb what the server writes,
so when the queue overflows depends on buffer sizes, not on the code; `test_a_consumer_that_falls_too_far_behind_is_
dropped_not_buffered` covers it deterministically in process.
"""

from __future__ import annotations

import asyncio
import json
import socket
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Literal

import httpx
import pytest
import uvicorn

from agent_kit.http import create_agent_app, create_user_app
from agent_kit.port import TurnInput
from agent_kit.testing import FakeAgent, Sleep, scripted_reply
from agent_kit.testing.sse import SseEvent, parse_event
from agent_kit.tools import AppToolSurface
from agent_kit.turns import TurnConfig, TurnRunner
from tests.agent_kit.test_http_credentials import REFUSED, holding_agent
from tests.agent_kit.test_http_turns import TOOL_TURN, Visibility, as_user, frames, host_principal
from tests.agent_kit.turn_domain import SYSTEM, domain
from tests.agent_kit.worlds import World, build_world
from tests.conftest import OWNER

DEADLINE = 10.0
"""Every network call, and every wait, is bounded by this."""

pytestmark = pytest.mark.live


class LiveServer:
    """One app on one real uvicorn server, serving as a task of the running event loop."""

    def __init__(self) -> None:
        """Bind and listen now, so the address is known before the app that will serve it exists."""
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(128)
        self.url = f"http://127.0.0.1:{self._sock.getsockname()[1]}"
        self._server: uvicorn.Server | None = None
        self._task: asyncio.Task[None] | None = None

    def serve(self, app: Any, *, lifespan: Literal["on", "off"] = "off") -> None:
        config = uvicorn.Config(app, log_level="warning", lifespan=lifespan, timeout_graceful_shutdown=1)
        self._server = uvicorn.Server(config)
        self._task = asyncio.create_task(self._server.serve(sockets=[self._sock]))

    async def stop(self) -> None:
        try:
            if self._server is not None and self._task is not None:
                self._server.should_exit = True
                await asyncio.wait_for(self._task, DEADLINE)
        finally:
            self._sock.close()


@dataclass
class Live:
    world: World
    runner: TurnRunner
    user: LiveServer
    agent_app: LiveServer
    client: httpx.AsyncClient

    @property
    def path(self) -> str:
        return f"/rooms/{self.world.room}/turns"

    async def start(self, op_id: str = "op-1", **body) -> httpx.Response:
        body.setdefault("text", "hello")
        return await self.client.post(
            self.user.url + self.path, headers=as_user("editor"), json={"op_id": op_id, **body}
        )

    @asynccontextmanager
    async def watch(
        self, *, query: str = "", headers: dict[str, str] | None = None, user: str = "editor"
    ) -> AsyncIterator[Events]:
        url = f"{self.user.url}{self.path}/events" + (f"?{query}" if query else "")
        async with self.client.stream("GET", url, headers={**as_user(user), **(headers or {})}) as response:
            assert response.status_code == 200, await response.aread()
            assert response.headers["content-type"].startswith("text/event-stream")
            yield Events(response)

    async def released(self) -> None:
        """Wait, within the deadline, until the runner holds no subscriber: the server noticed the disconnect."""

        async def wait() -> None:
            while self.runner._hub:  # noqa: ASYNC110 - the server's disconnect detection has no event to wait on
                await asyncio.sleep(0.01)

        await asyncio.wait_for(wait(), DEADLINE)


class Events:
    """The events of one open response, read as the server writes them."""

    def __init__(self, response: httpx.Response) -> None:
        self._lines = response.aiter_lines()
        self._block: list[str] = []

    async def next(self, within: float = DEADLINE) -> SseEvent:
        async with asyncio.timeout(within):
            async for line in self._lines:
                if line:
                    self._block.append(line)
                    continue
                block, self._block = "\n".join(self._block), []
                event = parse_event(block)
                if event is not None:
                    return event
        raise EOFError("the stream ended")

    async def until(self, name: str) -> list[SseEvent]:
        seen: list[SseEvent] = []
        while True:
            seen.append(await self.next())
            if seen[-1].event == name:
                return seen


@pytest.fixture(params=["memory", "sqlite"])
async def live(request, clock, runners) -> AsyncIterator[Callable[..., Any]]:
    stopped: list[Live] = []

    async def make(agent: FakeAgent, *, keepalive: float = 15.0, **config) -> Live:
        world = await build_world(request.param, clock, Visibility())
        user, agent_server = LiveServer(), LiveServer()
        surface = AppToolSurface(domain, endpoint=agent_server.url)
        runner = TurnRunner(
            world.service,
            agent=agent,
            credentials=world.credentials,
            tools=surface,
            system_principal=SYSTEM,
            config=TurnConfig(**config),
        )
        runners.append(runner)
        agent_app = create_agent_app(domain, world.service, runner)
        surface.bind(agent_app)
        user_app = create_user_app(
            domain, world.service, runner, host_principal, keepalive=keepalive, poll_interval=0.01
        )
        client = httpx.AsyncClient(timeout=httpx.Timeout(DEADLINE))
        user.serve(user_app)
        agent_server.serve(agent_app)
        harness = Live(world, runner, user, agent_server, client)
        stopped.append(harness)
        return harness

    yield make
    for harness in stopped:
        await harness.client.aclose()
        await harness.user.stop()
        await harness.agent_app.stop()


async def test_a_turn_started_over_the_wire_is_read_to_its_end(live):
    h = await live(FakeAgent(TOOL_TURN))
    async with h.watch() as events:
        started = await h.start()
        assert started.status_code == 202, started.text
        run_id = started.json()["run_id"]
        seen = await events.until("turn_ended")

    names = [e.event for e in seen]
    assert [n for n in names if n != "frame"][0] == "turn_started" and names[-1] == "turn_ended"
    assert names.count("turn_ended") == 1
    assert {"reply_delta", "tool_started", "tool_finished", "done", "frame"} <= set(names)
    assert all(e.data["run_id"] == run_id for e in seen if e.event != "frame")
    assert (await h.world.state())["notes"][0]["title"] == "Buy tape"


async def test_a_start_while_a_turn_runs_is_409_over_the_wire(live):
    h = await live(FakeAgent([Sleep(0.3), *scripted_reply("ok")]))
    first = await h.start("op-a")
    second = await h.start("op-b")
    assert first.status_code == 202
    assert second.status_code == 409
    assert second.json()["error"]["code"] == "turn_in_progress"


async def test_resuming_with_last_event_id_has_no_gap_and_no_duplicate(live):
    h = await live(FakeAgent(TOOL_TURN))
    async with h.watch() as events:
        await h.start()
        seen = await events.until("turn_ended")
    state = frames(seen)
    mark = next(e for e in state if e.id is not None)
    expected = state[state.index(mark) + 1 :]
    assert expected

    async with h.watch(headers={"Last-Event-ID": mark.id}) as again:
        got = [await again.next() for _ in expected]
        assert [(e.event, e.id, e.data) for e in got] == [(e.event, e.id, e.data) for e in expected]
        with pytest.raises(TimeoutError):
            await again.next(within=0.3)  # nothing more, nothing repeated


async def test_an_idle_stream_sends_keepalives(live):
    h = await live(FakeAgent(scripted_reply("ok")), keepalive=0.05)
    async with h.watch() as events:
        first, second = await events.next(), await events.next()
    assert (first.event, second.event) == ("keepalive", "keepalive")


async def test_a_client_that_disconnects_mid_stream_is_released_and_the_turn_goes_on(live):
    h = await live(FakeAgent([Sleep(0.3), *scripted_reply("ok")]))
    async with h.watch() as events:
        started = await h.start()
        await events.until("turn_started")
        assert h.runner._hub, "while it watches, the stream holds a subscription"
    await h.released()

    run_id = started.json()["run_id"]

    async def finished() -> dict:
        while True:  # noqa: ASYNC110 - polls the run record
            run = next(r for r in await h.world.runs() if r["id"] == run_id)
            if run["status"] != "running":
                return run
            await asyncio.sleep(0.01)

    assert (await asyncio.wait_for(finished(), DEADLINE))["status"] == "completed"


async def test_a_stranger_gets_404_before_any_stream_starts(live):
    h = await live(FakeAgent(scripted_reply("ok")))
    response = await h.client.get(h.user.url + h.path + "/events", headers=as_user("stranger"))
    assert response.status_code == 404
    assert not h.runner._hub


# --- the turn credential, over the wire -----------------------------------------------------------------


@dataclass
class Held:
    live: Live
    token: str
    run_id: str
    gate: asyncio.Event

    async def end(self) -> None:
        """Let the agent return, then wait for the run record to say it ended."""
        self.gate.set()

        async def wait() -> None:
            while (await self.live.world.runs())[0]["status"] == "running":  # noqa: ASYNC110 - polls the store
                await asyncio.sleep(0.01)

        await asyncio.wait_for(wait(), DEADLINE)


@pytest.fixture
async def held(live):
    """A turn the agent holds open with its credential in hand: what a remote agent would be given."""
    agent, hold = holding_agent()
    h = await live(agent)
    stream = await h.runner.start("room", h.world.room, OWNER, TurnInput(text="go"))
    await hold.arrivals(1)
    yield Held(h, hold.token(), stream.run_id, hold.gate)
    hold.gate.set()
    await asyncio.wait_for(stream.wait(), DEADLINE)


def refused(response: httpx.Response) -> None:
    assert response.status_code == 401
    assert response.content == REFUSED
    assert response.headers["www-authenticate"] == "Bearer"
    assert response.headers["content-type"] == "application/json"
    assert json.loads(response.content) == {
        "error": {"code": "credential_refused", "message": "credential refused", "retryable": False}
    }


async def agent_get(held: Held, headers: dict[str, str], room: str | None = None) -> httpx.Response:
    return await held.live.client.get(
        f"{held.live.agent_app.url}/rooms/{room or held.live.world.room}", headers=headers
    )


async def test_the_agents_credential_reads_and_writes_over_the_wire(held):
    headers = {"Authorization": f"Bearer {held.token}"}
    read = await agent_get(held, headers)
    assert read.status_code == 200
    write = await held.live.client.post(
        f"{held.live.agent_app.url}/rooms/{held.live.world.room}/notes",
        headers=headers,
        json={"op_id": "w-1", "data": {"title": "From the agent"}},
    )
    assert write.status_code == 201, write.text
    assert [n["title"] for n in (await held.live.world.state())["notes"]] == ["From the agent"]


async def test_no_credential_is_refused_byte_for_byte(held):
    refused(await agent_get(held, {}))


@pytest.mark.parametrize("header", ["Bearer", "Bearer not-a-token", "Basic dTpw", "Bearer ak1.e30.e30"])
async def test_a_malformed_credential_is_refused_byte_for_byte(held, header):
    refused(await agent_get(held, {"Authorization": header}))


async def test_a_credential_for_one_run_is_refused_on_another_aggregate(held):
    other = await held.live.world.another_room("Elsewhere")
    refused(await agent_get(held, {"Authorization": f"Bearer {held.token}"}, room=other))
    write = await held.live.client.post(
        f"{held.live.agent_app.url}/rooms/{other}/notes",
        headers={"Authorization": f"Bearer {held.token}"},
        json={"op_id": "x", "data": {"title": "t"}},
    )
    refused(write)
    assert (await held.live.world.service.get("room", other, SYSTEM)).aggregate["notes"] == []


async def test_an_ended_runs_credential_is_refused_byte_for_byte(held):
    headers = {"Authorization": f"Bearer {held.token}"}
    assert (await agent_get(held, headers)).status_code == 200
    await held.end()
    refused(await agent_get(held, headers))
    write = await held.live.client.post(
        f"{held.live.agent_app.url}/rooms/{held.live.world.room}/notes",
        headers=headers,
        json={"op_id": "late", "data": {"title": "t"}},
    )
    refused(write)
    assert (await held.live.world.state())["notes"] == []
