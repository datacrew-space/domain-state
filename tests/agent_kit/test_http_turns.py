"""Starting a turn and watching it over HTTP, as people with different access (issue #44, contract section 6)."""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from typing import Annotated, Any

import httpx
import pytest
from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from agent_kit.http import build_agent_router, create_agent_app, create_user_app
from agent_kit.port import AgentErrorCode, Done, ErrorEvent, ReplyDelta
from agent_kit.testing import CallTool, FakeAgent, Sleep, scripted_reply
from agent_kit.testing.sse import SseConnection, SseEvent
from agent_kit.tools import AppToolSurface
from agent_kit.turns import TurnConfig, TurnRunner
from domain_state.definition import Domain
from domain_state.model import Aggregate
from domain_state.ports import AllowAllAuthorizer
from domain_state.types import ActorKind, Principal
from tests.agent_kit.turn_domain import SYSTEM, domain
from tests.agent_kit.worlds import World, build_world
from tests.conftest import EDITOR, OWNER

TIMEOUT = 5
STRANGER = Principal(actor_id="u-stranger", actor_kind=ActorKind.human, role="owner")
READER = Principal(actor_id="u-reader", actor_kind=ActorKind.human, role="editor")
TOKENS = {"owner": OWNER, "editor": EDITOR, "stranger": STRANGER, "reader": READER}


class Visibility(AllowAllAuthorizer):
    """A stranger sees nothing; a reader sees everything and writes nothing."""

    async def can_read(self, principal, meta) -> bool:
        return principal.actor_id != STRANGER.actor_id

    async def can_write(self, principal, meta) -> bool:
        return principal.actor_id not in (STRANGER.actor_id, READER.actor_id)


_scheme = HTTPBearer(auto_error=False)


async def host_principal(credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_scheme)]) -> Principal:
    principal = TOKENS.get(credentials.credentials) if credentials else None
    if principal is None:
        raise HTTPException(status_code=401, detail="sign in")
    return principal


def as_user(name: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {name}"}


@dataclass
class Harness:
    world: World
    runner: TurnRunner
    agent: FakeAgent
    app: Any
    client: httpx.AsyncClient

    @property
    def path(self) -> str:
        return f"/rooms/{self.world.room}/turns"

    def stream(self, *, as_: str = "editor", query: str = "", headers: dict[str, str] | None = None) -> SseConnection:
        return SseConnection(self.app, f"{self.path}/events", query=query, headers={**as_user(as_), **(headers or {})})

    async def start(self, op_id: str = "op-1", as_: str = "editor", **body) -> httpx.Response:
        body.setdefault("text", "hello")
        return await self.client.post(self.path, headers=as_user(as_), json={"op_id": op_id, **body})

    async def ended(self, run_id: str) -> dict:
        async def wait() -> dict:
            while True:
                run = next((r for r in await self.world.runs() if r["id"] == run_id), None)
                if run is not None and run["status"] != "running":
                    return run
                await asyncio.sleep(0.005)

        return await asyncio.wait_for(wait(), TIMEOUT)


@pytest.fixture(params=["memory", "sqlite"])
async def build(request, clock, runners):
    clients: list[httpx.AsyncClient] = []

    async def make(agent: FakeAgent, *, keepalive: float = 15.0, poll: float = 0.01, **config) -> Harness:
        world = await build_world(request.param, clock, Visibility())
        surface = AppToolSurface(domain)
        runner = TurnRunner(
            world.service,
            agent=agent,
            credentials=world.credentials,
            tools=surface,
            system_principal=SYSTEM,
            config=TurnConfig(**config),
        )
        runners.append(runner)
        surface.bind(create_agent_app(domain, world.service, runner))
        app = create_user_app(domain, world.service, runner, host_principal, keepalive=keepalive, poll_interval=poll)
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://app.test")
        clients.append(client)
        return Harness(world, runner, agent, app, client)

    yield make
    for client in clients:
        await client.aclose()


def names(events: list[SseEvent]) -> list[str]:
    return [e.event for e in events]


# --- start ------------------------------------------------------------------------------------------------


async def test_a_turn_starts_with_202_and_the_run_id_and_never_a_credential(build):
    h = await build(FakeAgent(scripted_reply("Hello there", "conv-9")))
    response = await h.start(text="plan the week")

    assert response.status_code == 202, response.text
    body = response.json()
    assert set(body) == {"run_id", "aggregate_id", "conversation_ref", "started_at"}
    assert body["aggregate_id"] == h.world.room
    assert body["conversation_ref"] is None
    assert body["started_at"] is not None
    assert "ak1." not in response.text
    run = await h.ended(body["run_id"])
    assert (run["status"], run["started_by"], run["conversation_ref"]) == ("completed", EDITOR.actor_id, "conv-9")
    assert h.agent.calls[0].turn.text == "plan the week"


async def test_a_batch_of_typed_actions_starts_a_turn(build):
    h = await build(FakeAgent(scripted_reply("ok")))
    response = await h.start(text=None, actions=[{"name": "approve", "payload": {"note": "n-1"}}])
    assert response.status_code == 202, response.text
    await h.ended(response.json()["run_id"])
    [action] = h.agent.calls[0].turn.actions
    assert (action.name, action.payload) == ("approve", {"note": "n-1"})
    assert h.agent.calls[0].turn.text is None


async def test_a_conversation_ref_continues_that_conversation(build):
    h = await build(FakeAgent(scripted_reply("ok")))
    response = await h.start(conversation_ref="conv-earlier")
    await h.ended(response.json()["run_id"])
    assert h.agent.calls[0].conversation_ref == "conv-earlier"
    assert response.json()["conversation_ref"] == "conv-earlier"


@pytest.mark.parametrize(
    "body",
    [
        {"op_id": "x"},
        {"op_id": "x", "text": ""},
        {"op_id": "x", "text": None, "actions": []},
        {"op_id": "x", "text": "hi", "surprise": 1},
        {"op_id": "x", "actions": [{"name": "Not Valid"}]},
        {"text": "hi"},
    ],
)
async def test_a_request_that_is_not_a_turn_is_422_and_starts_nothing(build, body):
    h = await build(FakeAgent(scripted_reply("ok")))
    response = await h.client.post(h.path, headers=as_user("editor"), json=body)
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_failed"
    assert h.agent.calls == []
    assert await h.world.runs() == []


async def test_the_op_id_may_come_as_the_idempotency_key(build):
    h = await build(FakeAgent(scripted_reply("ok")))
    response = await h.client.post(
        h.path, headers={**as_user("editor"), "Idempotency-Key": "key-1"}, json={"text": "hi"}
    )
    assert response.status_code == 202, response.text
    clash = await h.client.post(
        h.path, headers={**as_user("editor"), "Idempotency-Key": "key-2"}, json={"text": "hi", "op_id": "key-3"}
    )
    assert clash.status_code == 422
    assert clash.json()["error"]["field"] == "op_id"


async def test_repeating_an_op_id_returns_the_original_and_does_not_run_the_agent_again(build):
    h = await build(FakeAgent([ReplyDelta(text="a"), Done(conversation_ref="c-1")]))
    first = await h.start("same-op")
    await h.ended(first.json()["run_id"])
    again = await h.start("same-op")

    assert again.status_code == 202
    assert again.json()["run_id"] == first.json()["run_id"]
    assert again.json()["aggregate_id"] == first.json()["aggregate_id"]
    assert len(h.agent.calls) == 1
    assert len(await h.world.runs()) == 1


async def test_a_start_while_a_turn_runs_is_refused_with_a_reason_and_writes_nothing(build):
    h = await build(FakeAgent([Sleep(30), Done(conversation_ref="c")]))
    first = await h.start("op-a")
    assert first.status_code == 202
    version = (await h.world.service.get("room", h.world.room, SYSTEM)).version
    runs = await h.world.runs()

    second = await h.start("op-b")
    assert second.status_code == 409
    error = second.json()["error"]
    assert error["code"] == "turn_in_progress"
    assert error["retryable"] is True
    assert (await h.world.service.get("room", h.world.room, SYSTEM)).version == version
    assert await h.world.runs() == runs
    assert len(h.agent.calls) <= 1, "the agent was not started again"

    retry = await h.start("op-a")
    assert retry.status_code == 409, "while the run is still going, even the same op_id waits for it"


async def test_an_unauthenticated_start_is_refused_and_starts_nothing(build):
    h = await build(FakeAgent(scripted_reply("ok")))
    response = await h.client.post(h.path, json={"op_id": "x", "text": "hi"})
    assert response.status_code == 401
    assert await h.world.runs() == []


@pytest.mark.parametrize("who", ["stranger", "reader"])
async def test_a_person_who_may_not_write_the_aggregate_cannot_start_a_turn(build, who):
    h = await build(FakeAgent(scripted_reply("ok")))
    version = (await h.world.service.get("room", h.world.room, SYSTEM)).version
    response = await h.start("op-x", as_=who)
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"
    assert (await h.world.service.get("room", h.world.room, SYSTEM)).version == version
    assert h.agent.calls == []


async def test_a_person_who_may_not_see_the_aggregate_gets_404_even_with_a_body_that_is_not_a_turn(build):
    h = await build(FakeAgent(scripted_reply("ok")))
    response = await h.client.post(h.path, headers=as_user("stranger"), json={"op_id": "x"})
    assert response.status_code == 404
    assert h.agent.calls == []
    assert await h.world.runs() == []


async def test_a_body_that_names_a_base_version_is_accepted_and_the_version_ignored(build):
    h = await build(FakeAgent(scripted_reply("ok")))
    response = await h.start("op-v", base_version=0)
    assert response.status_code == 202


async def test_a_turn_on_an_aggregate_that_does_not_exist_is_404(build):
    h = await build(FakeAgent(scripted_reply("ok")))
    response = await h.client.post(
        "/rooms/no-such-room/turns", headers=as_user("editor"), json={"op_id": "x", "text": "hi"}
    )
    assert response.status_code == 404


async def test_a_second_turn_may_start_once_the_first_has_ended(build):
    h = await build(FakeAgent(scripted_reply("ok")))
    first = await h.start("op-a")
    await h.ended(first.json()["run_id"])
    second = await h.start("op-b")
    assert second.status_code == 202
    assert second.json()["run_id"] != first.json()["run_id"]


# --- the stream -------------------------------------------------------------------------------------------

AGENT_EVENTS = {"turn_started", "reply_delta", "tool_started", "tool_finished", "done", "error", "turn_ended"}


def agent_events(events: list[SseEvent]) -> list[str]:
    return [e.event for e in events if e.event in AGENT_EVENTS]


def frames(events: list[SseEvent]) -> list[SseEvent]:
    return [e for e in events if e.event in ("frame", "full")]


async def whole_turn(h: Harness, stream: SseConnection, op_id: str = "op-1") -> list[SseEvent]:
    """Start a turn and read the stream up to its end."""
    response = await h.start(op_id)
    assert response.status_code == 202, response.text
    return await stream.until("turn_ended")


TOOL_TURN = [
    ReplyDelta(text="Adding "),
    CallTool("chat_create_notes", {"data": {"title": "Buy tape"}}),
    ReplyDelta(text="done"),
    Done(conversation_ref="conv-1"),
]


async def test_a_turn_streams_agent_events_and_state_frames_in_order(build):
    h = await build(FakeAgent(TOOL_TURN))
    async with h.stream() as stream:
        assert stream.status == 200
        assert stream.headers["content-type"].startswith("text/event-stream")
        assert stream.headers["cache-control"] == "no-cache"
        events = await whole_turn(h, stream)

    assert agent_events(events) == [
        "turn_started",
        "reply_delta",
        "tool_started",
        "tool_finished",
        "reply_delta",
        "done",
        "turn_ended",
    ]
    order = names(events)
    wrote = next(i for i, e in enumerate(events) if e.event == "frame" and e.data["collection"] == "notes")
    assert wrote < order.index("tool_finished"), "the note the tool wrote is on the stream before its tool_finished"
    assert order.count("turn_ended") == 1 and order[-1] == "turn_ended"
    ended = events[-1].data
    assert (ended["status"], ended["error_code"], ended["conversation_ref"]) == ("completed", None, "conv-1")
    assert ended["run_id"] == events[order.index("turn_started")].data["run_id"]
    [text] = [e.data["text"] for e in events if e.event == "reply_delta"][:1]
    assert text == "Adding "
    [tool] = [e.data for e in events if e.event == "tool_started"]
    assert tool["name"] == "chat_create_notes"


async def test_a_state_frame_carries_its_version_as_id_only_on_the_last_frame_of_a_version(build):
    h = await build(FakeAgent(TOOL_TURN))
    async with h.stream() as stream:
        events = await whole_turn(h, stream)
    state = frames(events)
    assert state
    by_version: dict[int, list[SseEvent]] = {}
    for event in state:
        by_version.setdefault(event.data["version"], []).append(event)
    for version, group in by_version.items():
        assert [e.id for e in group[:-1]] == [None] * (len(group) - 1)
        assert group[-1].id == str(version)
    versions = list(by_version)
    assert versions == sorted(versions)
    agent = [e for e in events if e.event in AGENT_EVENTS]
    assert all(e.id is None for e in agent), "agent events are not replayable, so they carry no id"


async def test_the_streamed_frames_are_the_frames_of_the_aggregate(build):
    h = await build(FakeAgent(TOOL_TURN))
    async with h.stream() as stream:
        events = await whole_turn(h, stream)
    history = await h.world.service.history("room", h.world.room, SYSTEM)
    streamed = [(e.data["version"], e.data["seq"], e.data["type"]) for e in frames(events)]
    stored = [(f.version, f.seq, f.type) for f in history if f.version > 1]
    assert streamed == stored


async def test_two_turns_in_a_row_each_end_with_exactly_one_turn_ended(build):
    h = await build(FakeAgent(scripted_reply("ok")))
    async with h.stream() as stream:
        first = await whole_turn(h, stream, "op-a")
        second = await whole_turn(h, stream, "op-b")
    assert names(first).count("turn_ended") == 1
    assert names(second).count("turn_ended") == 1
    assert first[-1].data["run_id"] != second[-1].data["run_id"]


async def test_a_failed_turn_also_ends_with_exactly_one_turn_ended(build):
    h = await build(FakeAgent([ReplyDelta(text="a"), ErrorEvent(code=AgentErrorCode.agent_failed, message="no")]))
    async with h.stream() as stream:
        events = await whole_turn(h, stream)
    assert agent_events(events) == ["turn_started", "reply_delta", "error", "turn_ended"]
    assert events[-1].data["status"] == "failed"
    assert events[-1].data["error_code"] == AgentErrorCode.agent_failed.value
    assert names(events).count("turn_ended") == 1


async def test_a_stream_with_nothing_to_say_sends_keepalives(build):
    h = await build(FakeAgent(scripted_reply("ok")), keepalive=0.05)
    async with h.stream() as stream:
        first, second = await stream.collect(2)
    assert (first.event, second.event) == ("keepalive", "keepalive")
    assert first.data == {} and first.id is None


async def resume_fixture(h: Harness) -> tuple[list[SseEvent], SseEvent]:
    async with h.stream() as stream:
        events = await whole_turn(h, stream)
    marks = [e for e in frames(events) if e.id is not None]
    return events, marks[0]


async def test_a_reconnect_with_since_version_gets_exactly_the_frames_it_missed(build):
    h = await build(FakeAgent(TOOL_TURN))
    events, mark = await resume_fixture(h)
    state = frames(events)
    expected = state[state.index(mark) + 1 :]
    assert expected

    async with h.stream(query=f"since_version={mark.id}") as again:
        got = await again.collect(len(expected))
        assert [(e.event, e.id, e.data) for e in got] == [(e.event, e.id, e.data) for e in expected]
        with pytest.raises(TimeoutError):
            await again.next(within=0.2)  # nothing missing, nothing repeated


async def test_last_event_id_resumes_the_same_way_and_since_version_wins(build):
    h = await build(FakeAgent(TOOL_TURN))
    events, mark = await resume_fixture(h)
    state = frames(events)
    expected = state[state.index(mark) + 1 :]

    async with h.stream(headers={"Last-Event-ID": mark.id}) as by_header:
        got = await by_header.collect(len(expected))
    assert [e.data for e in got] == [e.data for e in expected]

    async with h.stream(query=f"since_version={mark.id}", headers={"Last-Event-ID": "0"}) as both:
        got = await both.collect(len(expected))
        assert [e.data for e in got] == [e.data for e in expected]


async def test_a_reconnect_at_the_current_version_gets_nothing_until_something_changes(build):
    h = await build(FakeAgent(TOOL_TURN))
    events, _ = await resume_fixture(h)
    last = frames(events)[-1].id
    async with h.stream(query=f"since_version={last}") as stream:
        with pytest.raises(TimeoutError):
            await stream.next(within=0.2)


async def test_a_delete_in_the_missed_range_arrives_as_a_full_view(build):
    h = await build(FakeAgent(scripted_reply("ok")))
    since = (await h.world.service.get("room", h.world.room, SYSTEM)).version
    created = await h.client.post(
        f"/rooms/{h.world.room}/notes",
        headers=as_user("owner"),
        json={"op_id": "n-1", "data": {"title": "Short lived"}},
    )
    note_id = created.json()["changed"][0]["id"]
    deleted = await h.client.request(
        "DELETE",
        f"/rooms/{h.world.room}/notes/{note_id}",
        headers=as_user("owner"),
        json={"op_id": "n-2", "base_version": created.json()["version"]},
    )
    assert deleted.status_code == 200, deleted.text

    async with h.stream(query=f"since_version={since}") as stream:
        [full] = await stream.collect(1)
    version = (await h.world.service.get("room", h.world.room, SYSTEM)).version
    assert full.event == "full"
    assert full.id == str(version)
    assert full.data["reason"] == "deleted_in_range"
    assert full.data["aggregate"]["notes"] == []


@pytest.mark.parametrize("since", ["abc", "-1", "1.5", "99999"])
async def test_a_since_version_that_is_not_a_version_of_the_aggregate_is_422(build, since):
    h = await build(FakeAgent(scripted_reply("ok")))
    async with h.stream(query=f"since_version={since}") as stream:
        assert stream.status == 422
        error = json.loads(stream.body)["error"]
    assert error["code"] == "validation_failed"
    assert error["field"] == "since_version"
    assert h.runner._hub == {}, "a refused stream leaves no subscription behind"


async def test_a_bad_last_event_id_is_422_too(build):
    h = await build(FakeAgent(scripted_reply("ok")))
    async with h.stream(headers={"Last-Event-ID": "nope"}) as stream:
        assert stream.status == 422


async def test_a_person_who_may_not_read_the_aggregate_gets_404_and_no_stream(build):
    h = await build(FakeAgent(scripted_reply("ok")))
    async with h.stream(as_="stranger") as stream:
        assert stream.status == 404
        assert not stream.is_stream
    assert h.runner._hub == {}


async def test_an_unauthenticated_stream_is_401(build):
    h = await build(FakeAgent(scripted_reply("ok")))
    async with SseConnection(h.app, f"{h.path}/events") as stream:
        assert stream.status == 401
    assert h.runner._hub == {}


async def test_a_reader_may_watch_a_turn_they_cannot_start(build):
    h = await build(FakeAgent(scripted_reply("ok")))
    async with h.stream(as_="reader") as stream:
        assert stream.status == 200
        started = await h.start("op-a")
        events = await stream.until("turn_ended")
    assert started.status_code == 202
    assert events[-1].data["status"] == "completed"


async def test_a_client_that_disconnects_leaves_no_subscription_and_the_turn_goes_on(build):
    h = await build(FakeAgent([Sleep(0.2), *scripted_reply("ok")]))
    async with h.stream() as stream:
        started = await h.start("op-a")
        await stream.until("turn_started")
    assert h.runner._hub == {}
    run = await h.ended(started.json()["run_id"])
    assert run["status"] == "completed", "the turn does not depend on anyone watching"


async def test_a_consumer_that_falls_too_far_behind_is_dropped_not_buffered(build, caplog):
    caplog.set_level(logging.WARNING)
    deltas = [ReplyDelta(text="x") for _ in range(40)]
    h = await build(FakeAgent([*deltas, Done(conversation_ref="c")]), subscriber_queue=3)
    async with h.stream() as slow:
        slow.pause()
        started = await h.start("op-a")
        await h.ended(started.json()["run_id"])
        slow.resume()
        assert await slow.ended(), "the stream was ended by the server"
    assert "fell too far behind" in caplog.text
    assert h.runner._hub == {}

    # the same person reconnects and is brought up to date from the version they last had
    async with h.stream(query="since_version=1") as again:
        assert again.status == 200
        [catch_up] = await again.collect(1)
    assert catch_up.event == "frame"


async def test_a_stream_ends_when_the_runner_closes(build):
    h = await build(FakeAgent([Sleep(30)]))
    async with h.stream() as stream:
        await h.start("op-a")
        await stream.until("turn_started")
        await h.runner.aclose()
        assert await stream.ended()


# --- the description --------------------------------------------------------------------------------------


async def test_the_apps_description_names_both_routes_and_the_tools_do_not_offer_them(build):
    h = await build(FakeAgent(scripted_reply("ok")))
    spec = h.app.openapi()
    start = spec["paths"]["/rooms/{aggregate_id}/turns"]["post"]
    stream = spec["paths"]["/rooms/{aggregate_id}/turns/events"]["get"]
    assert (start["operationId"], stream["operationId"]) == ("chat_start_turn_room", "chat_stream_turns_room")
    assert "202" in start["responses"]
    assert "text/event-stream" in stream["responses"]["200"]["content"]
    offered = {d.name for d in h.runner.tools.definitions("agent:author")}
    assert "chat_create_notes" in offered
    assert not offered & {"chat_start_turn_room", "chat_stream_turns_room"}, "a model never starts turns"


def test_a_domain_that_uses_the_turns_path_is_refused_when_the_routes_are_built():
    clash = Domain("clash", roles=["owner"])

    class Thing(Aggregate):
        title: str

    things = clash.aggregate(Thing, name="thing", path="things")

    @things.verb("turns", roles=["owner"])
    def turns(draft, args) -> None:
        """Clashes with the turn routes."""

    with pytest.raises(ValueError, match="turns"):
        build_agent_router(clash, None, lambda: None)  # type: ignore[arg-type]
