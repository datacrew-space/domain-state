"""A turn through the letta_channel plugin, a fake channel bridge and the real MCP endpoint (issue #47).

Three real servers' worth of wire, all over loopback: the app's MCP endpoint (uvicorn), a fake channel bridge (an ASGI
app on uvicorn that speaks the seam's `POST /turn` and named SSE events), and the plugin's own httpx client. The fake
bridge plays the harness: it calls the app's MCP endpoint with the `toolCredential` it was handed in the request body.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import pytest
from mcp import MCPError
from pydantic import SecretStr
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response, StreamingResponse
from starlette.routing import Route

from agent_kit.http import create_agent_app
from agent_kit.mcp import McpSettings, mount_mcp
from agent_kit.plugins.letta_channel import LettaChannelAgent, LettaChannelConfig
from agent_kit.port import RemoteTools, TurnInput
from agent_kit.tools import AppToolSurface
from agent_kit.turns import TurnConfigError, TurnRunner
from domain_state.types import ActorKind
from tests.agent_kit.letta_channel_fake import BRIDGE_TOKEN, TOKEN_ENV, frame
from tests.agent_kit.test_live_mcp import payload, sdk_client
from tests.agent_kit.test_live_server import DEADLINE, LiveServer
from tests.agent_kit.turn_domain import SYSTEM, domain
from tests.agent_kit.worlds import World, build_world
from tests.conftest import OWNER

pytestmark = pytest.mark.live

Harness = Callable[[str, RemoteTools], Awaitable[None]]


class FakeBridge:
    """The seam's `/turn` over real HTTP. `harness(chat_id, tools)` is what the agent does with the tools it was given."""

    def __init__(self, harness: Harness) -> None:
        self.harness = harness
        self.bodies: list[dict[str, Any]] = []
        self.disconnected = asyncio.Event()
        self.app = Starlette(routes=[Route("/turn", self.turn, methods=["POST"])])

    async def turn(self, request: Request) -> Response:
        if request.headers.get("authorization") != f"Bearer {BRIDGE_TOKEN}":
            return PlainTextResponse("", status_code=401)
        body = await request.json()
        self.bodies.append(body)

        async def events() -> AsyncIterator[bytes]:
            try:
                yield b": open\n\n"
                tools = RemoteTools(endpoint=body["toolEndpoint"], credential=SecretStr(body["toolCredential"]))
                await self.harness(body["chatId"], tools)
                yield frame("token", {"delta": "Wrote "})
                yield frame("done", {"text": "Wrote it"})
            except asyncio.CancelledError:
                self.disconnected.set()
                raise

        return StreamingResponse(events(), media_type="text/event-stream")


@pytest.fixture
async def served(monkeypatch, clock, runners) -> AsyncIterator[Callable[..., Any]]:
    monkeypatch.setenv(TOKEN_ENV, BRIDGE_TOKEN)
    servers: list[LiveServer] = []

    async def make(harness: Harness) -> tuple[World, TurnRunner, FakeBridge]:
        world = await build_world("memory", clock)
        bridge, app_server, bridge_server = FakeBridge(harness), LiveServer(), LiveServer()
        servers.extend([app_server, bridge_server])
        settings = McpSettings(f"{app_server.url}/mcp")
        surface = AppToolSurface(domain, endpoint=settings.public_url)
        agent = LettaChannelAgent(
            LettaChannelConfig(bridge_url=bridge_server.url, bridge_token_env=TOKEN_ENV, app_name="demo")
        )
        runner = TurnRunner(
            world.service, agent=agent, credentials=world.credentials, tools=surface, system_principal=SYSTEM
        )
        runners.append(runner)
        app = create_agent_app(domain, world.service, runner)
        surface.bind(app)
        mount_mcp(app, runner, settings)
        app_server.serve(app, lifespan="on")
        bridge_server.serve(bridge.app)
        return world, runner, bridge

    yield make
    for server in servers:
        await server.stop()


async def test_two_concurrent_conversations_each_write_with_their_own_credential_and_it_dies_with_the_turn(served):
    held: dict[str, RemoteTools] = {}
    written: dict[str, Any] = {}
    arrived: dict[str, asyncio.Event] = {"demo:one": asyncio.Event(), "demo:two": asyncio.Event()}

    async def harness(chat_id: str, tools: RemoteTools) -> None:
        held[chat_id] = tools
        arrived[chat_id].set()
        await asyncio.wait_for(asyncio.gather(*(e.wait() for e in arrived.values())), DEADLINE)  # both turns are live
        async with sdk_client(tools, "auto") as client:
            written[chat_id] = await client.call_tool("chat_create_notes", {"data": {"title": f"from {chat_id}"}})

    world, runner, bridge = await served(harness)
    other = await world.another_room()
    first = await runner.start("room", world.room, OWNER, TurnInput(text="go"), conversation_ref="one")
    second = await runner.start("room", other, OWNER, TurnInput(text="go"), conversation_ref="two")
    ended = [await asyncio.wait_for(s.wait(), DEADLINE) for s in (first, second)]

    assert [(e.status, e.conversation_ref) for e in ended] == [("completed", "one"), ("completed", "two")]
    assert sorted(b["chatId"] for b in bridge.bodies) == ["demo:one", "demo:two"]
    assert all(set(b) == {"chatId", "text", "toolEndpoint", "toolCredential", "expiresIn"} for b in bridge.bodies)
    credentials = {chat: t.credential.get_secret_value() for chat, t in held.items()}
    assert credentials["demo:one"] != credentials["demo:two"]
    assert held["demo:one"].endpoint.endswith(f"/room/{world.room}")
    assert held["demo:two"].endpoint.endswith(f"/room/{other}")

    for chat, run, room in (("demo:one", first.run_id, world.room), ("demo:two", second.run_id, other)):
        assert not written[chat].is_error
        state = (await world.service.get("room", room, SYSTEM)).aggregate
        assert [n["title"] for n in state["notes"]] == [f"from {chat}"]
        note_id = next(c["id"] for c in payload(written[chat])["changed"] if c["collection"] == "notes")
        actor = (await world.service.history("room", room, SYSTEM, item_id=note_id))[-1].actor
        assert (actor.actor_kind, actor.agent_run_id) == (ActorKind.agent, run)

    for tools in held.values():  # the turn is over: its credential is refused
        with pytest.raises(BaseExceptionGroup) as refused:
            async with sdk_client(tools, "auto") as client:
                await client.list_tools()
        assert refused.group_contains(MCPError)
    assert [n["title"] for n in (await world.state())["notes"]] == ["from demo:one"]


async def test_a_conversation_continues_with_the_same_chat_id_and_only_the_new_text(served):
    async def harness(chat_id: str, tools: RemoteTools) -> None:
        return None

    world, runner, bridge = await served(harness)
    first = await runner.start("room", world.room, OWNER, TurnInput(text="first words"))
    await asyncio.wait_for(first.wait(), DEADLINE)
    second = await runner.start("room", world.room, OWNER, TurnInput(text="second words"))
    ended = await asyncio.wait_for(second.wait(), DEADLINE)

    assert ended.status == "completed"
    one, two = bridge.bodies
    assert one["chatId"] == two["chatId"] and one["chatId"].startswith("demo:conv-")
    assert (one["text"], two["text"]) == ("first words", "second words")


async def test_ending_the_turn_closes_the_stream_so_the_bridge_sees_the_hang_up(served):
    entered = asyncio.Event()

    async def harness(chat_id: str, tools: RemoteTools) -> None:
        entered.set()
        await asyncio.Event().wait()

    world, runner, bridge = await served(harness)
    stream = await runner.start("room", world.room, OWNER, TurnInput(text="go"))
    await asyncio.wait_for(entered.wait(), DEADLINE)
    await runner.aclose()

    await asyncio.wait_for(bridge.disconnected.wait(), DEADLINE)
    assert stream.run_id


async def test_a_surface_with_no_mcp_endpoint_is_refused_at_set_up(clock):
    world = await build_world("memory", clock)
    agent = LettaChannelAgent(
        LettaChannelConfig(bridge_url="http://bridge.invalid", bridge_token_env=TOKEN_ENV, app_name="demo")
    )
    with pytest.raises(TurnConfigError, match="endpoint"):
        TurnRunner(
            world.service,
            agent=agent,
            credentials=world.credentials,
            tools=AppToolSurface(domain),
            system_principal=SYSTEM,
        )
