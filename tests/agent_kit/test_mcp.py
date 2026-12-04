"""The tools over MCP, under the turn credential (issue #45, contract section 6, "MCP endpoint").

A remote agent harness is given the endpoint and the credential and reaches the same operations the inline tools
offer, through the same `AppToolSurface.execute`. These tests speak MCP's JSON-RPC over HTTP to the app in process; the
SDK's own client over a real socket is `test_live_mcp.py`.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import httpx
import pytest

from agent_kit.http import create_agent_app
from agent_kit.mcp import CALL_ID_META_KEY, McpConfigError, McpEndpoint, McpSettings, mount_mcp, tool_call_id
from agent_kit.port import RemoteTools, TurnInput
from agent_kit.testing import Callback, FakeAgent, scripted_reply
from agent_kit.tools import AppToolSurface, derive_tools
from agent_kit.turns import TurnConfig, TurnRunner
from domain_state.types import ActorKind
from tests.agent_kit.test_http_credentials import (
    REFUSALS,
    REFUSED,
    Held,
    assert_uniform_refusal,
    bearer,
    holding_agent,
)
from tests.agent_kit.turn_domain import SYSTEM, domain
from tests.agent_kit.worlds import World
from tests.conftest import OWNER

TIMEOUT = 5
ROLE = "agent:author"
PUBLIC_URL = "http://app.test/mcp"
ACCEPT = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


@asynccontextmanager
async def serving(app: Any) -> AsyncIterator[None]:
    """Run the app's lifespan (which runs the MCP SDK's task group) in one task, so it is entered and left by the same
    task as anyio requires, whichever task a fixture's teardown runs in."""
    started, stop = asyncio.Event(), asyncio.Event()

    async def hold() -> None:
        async with app.router.lifespan_context(app):
            started.set()
            await stop.wait()

    task = asyncio.create_task(hold())
    await asyncio.wait_for(
        asyncio.wait({task, asyncio.create_task(started.wait())}, return_when=asyncio.FIRST_COMPLETED), TIMEOUT
    )
    if task.done():
        task.result()
    try:
        yield
    finally:
        stop.set()
        await asyncio.wait_for(task, TIMEOUT)


class SlowSurface(AppToolSurface):
    """The tool layer with a pause before each call, to make a call outlast the silence limit."""

    delay = 0.0

    async def execute(self, claims, call):
        if self.delay:
            await asyncio.sleep(self.delay)
        return await super().execute(claims, call)


@dataclass
class Mcp:
    """One MCP client, as a harness has it: a URL, a credential and JSON-RPC over POST."""

    client: httpx.AsyncClient
    path: str
    token: str | None

    def headers(self, **extra: str) -> dict[str, str]:
        return {**ACCEPT, **({"Authorization": f"Bearer {self.token}"} if self.token else {}), **extra}

    async def post(self, method: str, params: dict[str, Any] | None = None, *, id: Any = 1, **headers: str):
        body: dict[str, Any] = {"jsonrpc": "2.0", "id": id, "method": method}
        if params is not None:
            body["params"] = params
        return await self.client.post(self.path, headers=self.headers(**headers), json=body)

    async def tools(self) -> list[dict[str, Any]]:
        response = await self.post("tools/list")
        assert response.status_code == 200, response.text
        return response.json()["result"]["tools"]

    async def call(
        self, name: str, arguments: dict[str, Any] | None = None, *, id: Any = 1, call_id: str | None = None
    ):
        params: dict[str, Any] = {"name": name, "arguments": arguments or {}}
        if call_id is not None:
            params["_meta"] = {CALL_ID_META_KEY: call_id}
        response = await self.post("tools/call", params, id=id)
        assert response.status_code == 200, response.text
        result = response.json()["result"]
        (block,) = result["content"]
        return result.get("isError", False), json.loads(block["text"])


@dataclass
class Setup:
    world: World
    runner: TurnRunner
    held: Held
    client: httpx.AsyncClient
    run_id: str
    app: Any
    surface: SlowSurface

    def mcp(self, token: str | None = None, room: str | None = None) -> Mcp:
        return Mcp(self.client, f"/mcp/room/{room or self.world.room}", self.held.token() if token is None else token)

    def url(self, tail: str = "") -> str:
        return f"/rooms/{self.world.room}{tail}"

    async def wait_for_end(self) -> None:
        async def wait() -> None:
            while (await self.world.runs())[0]["status"] == "running":  # noqa: ASYNC110 - polls the store
                await asyncio.sleep(0.005)

        self.held.gate.set()
        await asyncio.wait_for(wait(), TIMEOUT)

    async def notes(self) -> list[dict[str, Any]]:
        return (await self.world.state())["notes"]


def build(world: World, runners: list[TurnRunner], agent: FakeAgent, settings: McpSettings | None = None, **config):
    """A runner whose remote agent is served the tools over MCP by the agent app: `(runner, app, surface)`."""
    settings = settings or McpSettings(PUBLIC_URL)
    surface = SlowSurface(domain, endpoint=settings.public_url)
    runner = TurnRunner(
        world.service,
        agent=agent,
        credentials=world.credentials,
        tools=surface,
        system_principal=SYSTEM,
        config=TurnConfig(**config),
    )
    runners.append(runner)
    app = create_agent_app(domain, world.service, runner)
    surface.bind(app)
    mount_mcp(app, runner, settings)
    return runner, app, surface


@pytest.fixture
async def setup(world, runners):
    agent, held = holding_agent()
    runner, app, surface = build(world, runners, agent)
    transport = httpx.ASGITransport(app=app)
    async with (
        serving(app),
        httpx.AsyncClient(transport=transport, base_url="http://app.test") as c,
    ):
        stream = await runner.start("room", world.room, OWNER, TurnInput(text="go"))
        await held.arrivals(1)
        yield Setup(world, runner, held, c, stream.run_id, app, surface)
        held.gate.set()
        await asyncio.wait_for(stream.wait(), TIMEOUT)


# --- the same tools ---------------------------------------------------------------------------------


async def test_the_mcp_tools_are_the_inline_tool_definitions_name_for_name_and_schema_for_schema(setup):
    offered = {t["name"]: t for t in await setup.mcp().tools()}
    inline = {d.name: d for d in setup.runner.tools.definitions(ROLE)}
    derived = {t.definition.name: t.definition for t in derive_tools(setup.app.openapi(), ROLE, domain)}
    assert inline == derived
    assert set(offered) == set(inline) and "chat_create_notes" in offered
    for name, definition in inline.items():
        assert offered[name]["inputSchema"] == definition.parameters, name
        assert offered[name]["description"] == definition.description, name
    assert "chat_clear_notes_room" not in offered, "owner only, as inline"


async def test_the_endpoint_is_the_url_the_agent_was_handed(setup):
    assert setup.held.tools[0].endpoint == f"{PUBLIC_URL}/room/{setup.world.room}"
    assert setup.surface.endpoint == PUBLIC_URL


async def test_the_endpoint_is_not_part_of_the_described_api(setup):
    assert not [p for p in setup.app.openapi()["paths"] if p.startswith("/mcp")]


# --- a remote turn ----------------------------------------------------------------------------------


async def test_a_scripted_remote_turn_reads_and_writes_through_mcp_attributed_to_the_run(world, runners):
    seen: list[Any] = []

    async def harness(tools: RemoteTools) -> None:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://app.test") as client:
            mcp = Mcp(client, tools.endpoint.removeprefix("http://app.test"), tools.credential.get_secret_value())
            seen.append(await mcp.call("chat_get_room"))
            seen.append(await mcp.call("chat_create_notes", {"data": {"title": "From MCP"}}, id=2))
            seen.append(await mcp.call("chat_get_room", id=3))

    agent = FakeAgent([Callback(harness), *scripted_reply("done")], tool_mode="remote")
    runner, app, _ = build(world, runners, agent)
    async with serving(app):
        stream = await runner.start("room", world.room, OWNER, TurnInput(text="write a note"))
        ended = await asyncio.wait_for(stream.wait(), TIMEOUT)
    assert ended.status == "completed"

    (before_error, before), (write_error, write), (after_error, after) = seen
    assert not (before_error or write_error or after_error)
    assert before["aggregate"]["notes"] == [] and [n["title"] for n in after["aggregate"]["notes"]] == ["From MCP"]
    note_id = next(c["id"] for c in write["changed"] if c["collection"] == "notes")
    frames = await world.service.history("room", world.room, SYSTEM, item_id=note_id)
    actor = frames[-1].actor
    assert (actor.actor_kind, actor.agent_run_id) == (ActorKind.agent, stream.run_id)


async def test_a_call_through_mcp_is_refused_by_the_route_as_it_is_inline_with_the_rule_and_the_next_step(setup):
    mcp = setup.mcp()
    is_error, content = await mcp.call("chat_create_notes", {"data": {"title": "x", "pinned": True}})
    assert is_error
    error = content["error"]
    assert error["code"] == "field_not_writable" and error["message"] and error["hint"]
    assert await setup.notes() == []
    is_error, content = await mcp.call("chat_no_such_tool")
    assert (is_error, content["error"]["code"]) == (True, "unknown_tool")
    is_error, content = await mcp.call("chat_create_notes", {"aggregate_id": "other", "data": {"title": "x"}})
    assert (is_error, content["error"]["code"]) == (True, "invalid_arguments")


# --- credentials: refused over MCP exactly as over HTTP ---------------------------------------------


async def test_no_credential_is_refused_over_mcp_as_over_http(setup):
    http = await setup.client.get(setup.url())
    for method, params in (("tools/list", None), ("tools/call", {"name": "chat_get_room", "arguments": {}})):
        response = await setup.mcp(token="").post(method, params)
        assert (response.status_code, response.content, response.headers["www-authenticate"]) == (
            http.status_code,
            http.content,
            http.headers["www-authenticate"],
        )
        assert_uniform_refusal(response)


@pytest.mark.parametrize("header", ["Bearer", "Bearer not-a-token", "Basic dTpw", "Bearer ak1.e30.e30", "Bearer  "])
async def test_a_malformed_credential_is_refused_over_mcp(setup, header):
    response = await setup.client.post(
        setup.mcp().path,
        headers={**ACCEPT, "Authorization": header},
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
    )
    assert_uniform_refusal(response)


@pytest.mark.parametrize("case", sorted(REFUSALS))
async def test_a_credential_that_does_not_belong_is_refused_over_mcp_as_over_http(setup, case):
    token = await REFUSALS[case](setup)
    http = await setup.client.get(setup.url(), headers=bearer(token))
    mcp = setup.mcp(token)
    listed = await mcp.post("tools/list")
    called = await mcp.post(
        "tools/call", {"name": "chat_create_notes", "arguments": {"data": {"title": "smuggled"}}}, id=2
    )
    for response in (listed, called):
        assert_uniform_refusal(response)
        assert (response.status_code, response.content, dict(response.headers).get("www-authenticate")) == (
            http.status_code,
            http.content,
            http.headers.get("www-authenticate"),
        )
    assert await setup.notes() == [], "a refused call wrote nothing"


async def test_an_ended_runs_credential_is_refused_at_once(setup):
    mcp = setup.mcp()
    assert (await mcp.post("tools/list")).status_code == 200
    await setup.wait_for_end()
    response = await mcp.post("tools/call", {"name": "chat_create_notes", "arguments": {"data": {"title": "late"}}})
    assert_uniform_refusal(response)
    assert response.content == REFUSED
    assert await setup.notes() == []


async def test_a_credential_cannot_be_used_on_another_aggregates_mcp_url(setup):
    other = await setup.world.another_room("Elsewhere")
    response = await setup.mcp(room=other).post("tools/list")
    assert_uniform_refusal(response)
    assert_uniform_refusal(await setup.client.post("/mcp/ghost/x", headers=setup.mcp().headers(), json={}))


async def test_a_store_that_does_not_answer_is_a_503_and_not_a_refusal(world, runners):
    agent, held = holding_agent()
    runner, app, _ = build(world, runners, agent, store_deadline=timedelta(milliseconds=50))
    original = world.service.get
    async with serving(app):
        stream = await runner.start("room", world.room, OWNER, TurnInput(text="go"))
        await held.arrivals(1)

        async def hang(type_name, aggregate_id, principal, *args, **kwargs):
            if principal is SYSTEM:
                await asyncio.Event().wait()
            return await original(type_name, aggregate_id, principal, *args, **kwargs)

        world.service.get = hang  # type: ignore[method-assign]
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://app.test") as client:
                response = await Mcp(client, f"/mcp/room/{world.room}", held.token()).post("tools/list")
        finally:
            world.service.get = original  # type: ignore[method-assign]
        held.gate.set()
        await asyncio.wait_for(stream.wait(), TIMEOUT)
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "dependency_unavailable"


# --- idempotency ------------------------------------------------------------------------------------


async def test_a_retried_call_replays_as_it_does_inline(setup):
    mcp = setup.mcp()
    args = {"data": {"title": "once"}}
    first = await mcp.call("chat_create_notes", args, id=7)
    again = await mcp.call("chat_create_notes", args, id=7)
    assert first == again and not first[0]
    assert [n["title"] for n in await setup.notes()] == ["once"], "the retry did not write again"


async def test_a_reused_request_id_for_a_different_call_neither_replays_nor_is_refused(setup):
    """A stateless client may restart its ids, and two clients both start at 1."""
    one, other = setup.mcp(), setup.mcp()
    first = await one.call("chat_create_notes", {"data": {"title": "A"}}, id=1)
    second = await other.call("chat_create_notes", {"data": {"title": "B"}}, id=1)
    third = await other.call("chat_get_room", id=1)
    assert not (first[0] or second[0] or third[0]), (first, second, third)
    assert sorted(n["title"] for n in await setup.notes()) == ["A", "B"]
    assert [n["title"] for n in third[1]["aggregate"]["notes"]] == ["A", "B"]


async def test_the_same_call_under_a_new_request_id_is_a_new_call_unless_the_client_names_it(setup):
    mcp = setup.mcp()
    args = {"data": {"title": "twice"}}
    await mcp.call("chat_create_notes", args, id=1)
    await mcp.call("chat_create_notes", args, id=2)
    assert len(await setup.notes()) == 2, "two requests are two calls"
    named_a = await mcp.call("chat_create_notes", {"data": {"title": "named"}}, id=3, call_id="call-9")
    named_b = await mcp.call("chat_create_notes", {"data": {"title": "named"}}, id=4, call_id="call-9")
    assert named_a == named_b
    assert len(await setup.notes()) == 3, "a named call is replayed whatever the request id"


async def test_a_named_call_id_with_other_arguments_is_idempotency_mismatch_as_inline(setup):
    mcp = setup.mcp()
    await mcp.call("chat_create_notes", {"data": {"title": "first"}}, call_id="call-1")
    is_error, content = await mcp.call("chat_create_notes", {"data": {"title": "second"}}, call_id="call-1", id=2)
    assert is_error and content["error"]["code"] == "idempotency_mismatch"
    assert [n["title"] for n in await setup.notes()] == ["first"]


@pytest.mark.parametrize("named", ["", "has space", "x" * 129, "semi;colon"])
async def test_a_named_call_id_that_is_not_a_plain_id_is_refused_before_any_write(setup, named):
    is_error, content = await setup.mcp().call("chat_create_notes", {"data": {"title": "x"}}, call_id=named)
    assert is_error and content["error"]["code"] == "invalid_arguments"
    assert await setup.notes() == []


def test_the_call_id_depends_on_the_request_id_the_tool_and_the_arguments_not_on_their_order():
    base = tool_call_id(1, "t", {"a": 1, "b": 2}, None)
    assert base == tool_call_id(1, "t", {"b": 2, "a": 1}, None)
    assert (
        len({base, tool_call_id(2, "t", {"a": 1, "b": 2}, None), tool_call_id("1", "t", {"a": 1, "b": 2}, None)}) == 3
    )
    assert base != tool_call_id(1, "u", {"a": 1, "b": 2}, None)
    assert base != tool_call_id(1, "t", {"a": 1, "b": 3}, None)
    assert tool_call_id(1, "t", {}, {CALL_ID_META_KEY: "mine"}) == "mine"


# --- turn activity ----------------------------------------------------------------------------------


async def test_a_remote_tool_call_is_activity_for_the_stall_watchdog_as_an_inline_one_is(world, runners):
    async def run(through_a_tool: bool) -> str:
        async def harness(tools: RemoteTools) -> None:
            if not through_a_tool:
                await asyncio.sleep(0.4)
                return
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://app.test") as c:
                mcp = Mcp(c, tools.endpoint.removeprefix("http://app.test"), tools.credential.get_secret_value())
                await mcp.call("chat_get_room")

        agent = FakeAgent([Callback(harness), *scripted_reply("fine")], tool_mode="remote")
        runner, app, surface = build(
            world, runners, agent, heartbeat_limit=timedelta(milliseconds=100), tool_deadline=timedelta(seconds=5)
        )
        surface.delay = 0.4
        async with serving(app):
            ended = await asyncio.wait_for(
                (await runner.start("room", world.room, OWNER, TurnInput(text="go"))).wait(), 10
            )
        return ended.status

    assert await run(through_a_tool=False) == "failed", "silence of that length stalls the turn"
    assert await run(through_a_tool=True) == "completed", "the same time spent in a tool call is activity"


async def test_a_remote_tool_call_has_the_tool_deadline_and_the_inline_timeout_result(world, runners):
    results: list[Any] = []

    async def harness(tools: RemoteTools) -> None:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://app.test") as c:
            mcp = Mcp(c, tools.endpoint.removeprefix("http://app.test"), tools.credential.get_secret_value())
            results.append(await mcp.call("chat_get_room"))

    agent = FakeAgent([Callback(harness), *scripted_reply("fine")], tool_mode="remote")
    runner, app, surface = build(world, runners, agent, tool_deadline=timedelta(milliseconds=50))
    surface.delay = 5
    async with serving(app):
        await asyncio.wait_for((await runner.start("room", world.room, OWNER, TurnInput(text="go"))).wait(), 10)
    assert results == [(True, {"error": {"code": "tool_timeout", "message": "the tool call timed out"}})]


# --- hosts, origins, logs ---------------------------------------------------------------------------


async def test_a_host_that_is_not_the_public_one_is_refused_so_dns_rebinding_cannot_reach_the_endpoint(setup):
    response = await setup.mcp().post("tools/list", Host="evil.example")
    assert response.status_code == 421
    assert (await setup.mcp().post("tools/list")).status_code == 200


async def test_an_origin_that_is_not_the_public_one_is_refused(setup):
    assert (await setup.mcp().post("tools/list", Origin="http://evil.example")).status_code == 403
    assert (await setup.mcp().post("tools/list", Origin="http://app.test")).status_code == 200


async def test_behind_a_proxy_the_public_host_and_a_listed_internal_host_are_accepted(world, runners):
    agent, held = holding_agent()
    settings = McpSettings("https://agents.example.com/mcp", extra_hosts=("app.internal:*",))
    runner, app, _ = build(world, runners, agent, settings)
    async with serving(app):
        stream = await runner.start("room", world.room, OWNER, TurnInput(text="go"))
        await held.arrivals(1)
        assert held.tools[0].endpoint == f"https://agents.example.com/mcp/room/{world.room}"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://app.test") as client:
            mcp = Mcp(client, f"/mcp/room/{world.room}", held.token())
            statuses = {
                host: (await mcp.post("tools/list", Host=host)).status_code
                for host in ("agents.example.com", "app.internal:8000", "app.test", "evil.example")
            }
        held.gate.set()
        await asyncio.wait_for(stream.wait(), TIMEOUT)
    assert statuses == {"agents.example.com": 200, "app.internal:8000": 200, "app.test": 421, "evil.example": 421}


async def test_nothing_secret_reaches_the_logs(setup, caplog):
    caplog.set_level(logging.DEBUG)
    token = setup.held.token()
    mcp = setup.mcp()
    await mcp.tools()
    await mcp.call("chat_create_notes", {"data": {"title": "ARGUMENT-TEXT-5519"}})
    await mcp.call("chat_create_notes", {"data": {"title": "x", "pinned": True, "body": "ARGUMENT-TEXT-5520"}}, id=2)
    for refused in (token[:-3] + "AAA", "garbage"):
        await setup.mcp(refused).post("tools/list")
    await setup.wait_for_end()
    await mcp.post("tools/list")
    text = caplog.text
    for secret in (token, token.split(".")[1], token[:-3], "ARGUMENT-TEXT-5519", "ARGUMENT-TEXT-5520"):
        assert secret not in text, secret
    assert "credential refused" in text, "the server log keeps the reason"


# --- set-up errors ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    ["", "app.test/mcp", "ftp://app.test/mcp", "http://u:p@app.test/mcp", "http://app.test/mcp?x=1", "http:///mcp"],
)
def test_a_public_url_that_cannot_be_served_is_refused(url):
    with pytest.raises(McpConfigError):
        McpSettings(url)


async def test_the_surface_endpoint_must_be_the_url_that_is_served(world, runners):
    agent, _ = holding_agent()
    runner, _, _ = build(world, runners, agent)
    with pytest.raises(McpConfigError, match="endpoint"):
        McpEndpoint(runner, McpSettings("http://app.test/other"))


async def test_a_handler_never_runs_for_a_request_that_was_not_authenticated(setup):
    """The claims are put on the request by the endpoint alone; a request that reaches the SDK without them fails."""
    endpoint = next(
        r for r in setup.app.router.routes if getattr(r, "path", "") == "/mcp/{aggregate_type}/{aggregate_id}"
    )
    manager = endpoint.app.manager
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/mcp/room/x",
        "raw_path": b"/mcp/room/x",
        "query_string": b"",
        "headers": [(b"host", b"app.test"), *((k.lower().encode(), v.encode()) for k, v in ACCEPT.items())],
        "path_params": {},
    }
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).encode()
    sent: list[dict[str, Any]] = []

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message):
        sent.append(message)

    await manager.handle_request(scope, receive, send)
    payload = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    assert b"error" in payload and b"tools" not in payload
