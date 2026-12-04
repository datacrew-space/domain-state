"""The MCP endpoint against a real uvicorn server, driven by the MCP SDK's own client (issue #45).

`test_mcp.py` speaks JSON-RPC to the app in process. Here a remote agent harness, played by the SDK's real client, is
handed the endpoint and the credential by the runner and reads and writes through them over a loopback socket:
framing, the initialize handshake, `tools/list` and `tools/call` as an unmodified client sends them. The server runs
as a task of the test's event loop, as in `test_live_server.py`.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

import httpx
import httpx2
import pytest
from mcp import Client, MCPError
from mcp.client.streamable_http import streamable_http_client

from agent_kit.http import create_agent_app
from agent_kit.mcp import McpSettings, mount_mcp
from agent_kit.port import RemoteTools, TurnInput
from agent_kit.testing import Callback, FakeAgent, scripted_reply
from agent_kit.tools import AppToolSurface
from agent_kit.turns import TurnRunner
from domain_state.types import ActorKind
from tests.agent_kit.test_http_credentials import REFUSED
from tests.agent_kit.test_live_server import DEADLINE, LiveServer
from tests.agent_kit.turn_domain import SYSTEM, domain
from tests.agent_kit.worlds import World, build_world
from tests.conftest import OWNER

pytestmark = pytest.mark.live

MODES = ["legacy", "auto"]
"""The client's handshake: the initialize handshake, or discovery with a fall back to it."""


def sdk_client(tools: RemoteTools, mode: str, token: str | None = None) -> Client:
    """The SDK's client, pointed at the endpoint and presenting the credential as any harness would."""
    secret = tools.credential.get_secret_value() if token is None else token
    http = httpx2.AsyncClient(headers={"Authorization": f"Bearer {secret}"}, timeout=DEADLINE)
    return Client(streamable_http_client(tools.endpoint, http_client=http), mode=mode)


def payload(result: Any) -> Any:
    (block,) = result.content
    return json.loads(block.text)


@pytest.fixture(params=["memory", "sqlite"])
async def served(request, clock, runners) -> AsyncIterator[Any]:
    servers: list[LiveServer] = []

    async def make(script) -> tuple[World, TurnRunner, str]:
        world = await build_world(request.param, clock)
        server = LiveServer()
        servers.append(server)
        settings = McpSettings(f"{server.url}/mcp")
        surface = AppToolSurface(domain, endpoint=settings.public_url)
        runner = TurnRunner(
            world.service,
            agent=FakeAgent(script, tool_mode="remote"),
            credentials=world.credentials,
            tools=surface,
            system_principal=SYSTEM,
        )
        runners.append(runner)
        app = create_agent_app(domain, world.service, runner)
        surface.bind(app)
        mount_mcp(app, runner, settings)
        server.serve(app, lifespan="on")
        return world, runner, server.url

    yield make
    for server in servers:
        await server.stop()


@pytest.mark.parametrize("mode", MODES)
async def test_the_sdk_client_reads_and_writes_through_the_endpoint_attributed_to_the_run(served, mode):
    seen: dict[str, Any] = {}

    async def harness(tools: RemoteTools) -> None:
        async with sdk_client(tools, mode) as client:
            listed = await client.list_tools()
            seen["names"] = sorted(t.name for t in listed.tools)
            seen["before"] = payload(await client.call_tool("chat_get_room", {}))
            seen["write"] = await client.call_tool("chat_create_notes", {"data": {"title": "Over the wire"}})
            seen["pinned"] = await client.call_tool("chat_create_notes", {"data": {"title": "x", "pinned": True}})
            seen["after"] = payload(await client.call_tool("chat_get_room", {}))

    world, runner, _ = await served([Callback(harness), *scripted_reply("done")])
    stream = await runner.start("room", world.room, OWNER, TurnInput(text="write a note"))
    ended = await asyncio.wait_for(stream.wait(), DEADLINE)

    assert ended.status == "completed"
    assert "chat_create_notes" in seen["names"] and "chat_clear_notes_room" not in seen["names"]
    assert seen["before"]["aggregate"]["notes"] == []
    assert not seen["write"].is_error
    assert seen["pinned"].is_error and payload(seen["pinned"])["error"]["code"] == "field_not_writable"
    assert [n["title"] for n in seen["after"]["aggregate"]["notes"]] == ["Over the wire"]
    note_id = next(c["id"] for c in payload(seen["write"])["changed"] if c["collection"] == "notes")
    actor = (await world.service.history("room", world.room, SYSTEM, item_id=note_id))[-1].actor
    assert (actor.actor_kind, actor.agent_run_id) == (ActorKind.agent, stream.run_id)


@pytest.mark.parametrize("mode", MODES)
async def test_the_sdk_client_is_refused_without_a_live_credential(served, mode):
    held: dict[str, RemoteTools] = {}
    gate = asyncio.Event()

    async def harness(tools: RemoteTools) -> None:
        held["tools"] = tools
        await gate.wait()

    world, runner, _ = await served([Callback(harness), *scripted_reply("done")])
    stream = await runner.start("room", world.room, OWNER, TurnInput(text="go"))
    while "tools" not in held:  # noqa: ASYNC110 - no event to wait on
        await asyncio.sleep(0.01)
    tools = held["tools"]
    token = tools.credential.get_secret_value()

    async with httpx.AsyncClient(timeout=DEADLINE) as raw:
        refused = [
            await raw.post(tools.endpoint, json={}),
            await raw.post(tools.endpoint, json={}, headers={"Authorization": f"Bearer {token[:-3]}AAA"}),
        ]
    for response in refused:
        assert (response.status_code, response.content) == (401, REFUSED)
        assert response.headers["www-authenticate"] == "Bearer"

    with pytest.raises(BaseExceptionGroup) as refused_client:
        async with sdk_client(tools, mode, token="not-a-credential") as client:
            await client.list_tools()
    assert refused_client.group_contains(MCPError)

    gate.set()
    await asyncio.wait_for(stream.wait(), DEADLINE)
    with pytest.raises(BaseExceptionGroup) as refused_client:
        async with sdk_client(tools, mode) as client:
            await client.list_tools()
    assert refused_client.group_contains(MCPError), "an ended run's credential is refused at once"
    assert (await world.state())["notes"] == []
