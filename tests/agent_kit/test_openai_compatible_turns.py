"""A full turn through the turn runner and the app's own routes, against a fake endpoint (issue #46)."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass

import httpx
import pytest

from agent_kit.http import create_agent_app, create_user_app
from agent_kit.plugins.openai_compatible import InlineToolsRequiredError, OpenAICompatibleAgent, OpenAICompatibleConfig
from agent_kit.port import AgentErrorCode, AgentEvent, ErrorEvent, RemoteTools, ReplyDelta, ToolFinished, TurnInput
from agent_kit.tools import AppToolSurface
from agent_kit.turns import TurnConfig, TurnRunner
from domain_state.types import ActorKind
from tests.agent_kit.fake_endpoint import BASE_URL, FakeEndpoint, text_chunks, tool_chunks
from tests.agent_kit.turn_domain import SYSTEM, domain
from tests.agent_kit.worlds import World
from tests.conftest import OWNER

TIMEOUT = 5


async def owner() -> object:
    return OWNER


@dataclass
class Rig:
    world: World
    runner: TurnRunner
    endpoint: FakeEndpoint
    client: httpx.AsyncClient

    async def turn(self, text: str = "hello") -> tuple[list[AgentEvent], object]:
        stream = await self.runner.start("room", self.world.room, OWNER, TurnInput(text=text))
        events = [event async for event in stream]
        return events, await asyncio.wait_for(stream.wait(), TIMEOUT)

    async def notes_over_http(self) -> list[str]:
        response = await self.client.get(f"/rooms/{self.world.room}")
        assert response.status_code == 200, response.text
        return [note["title"] for note in response.json()["aggregate"]["notes"]]


@pytest.fixture
async def rig(world, runners):
    clients: list[httpx.AsyncClient] = []

    def build(steps: list, *, runner_config: TurnConfig | None = None, **settings) -> Rig:
        endpoint = FakeEndpoint(steps)
        config = OpenAICompatibleConfig(base_url=BASE_URL, model="test-model", **settings)
        agent = OpenAICompatibleAgent(config, transport=endpoint.transport)
        surface = AppToolSurface(domain)
        runner = TurnRunner(
            world.service,
            agent=agent,
            credentials=world.credentials,
            tools=surface,
            system_principal=SYSTEM,
            config=runner_config or TurnConfig(transcript_collection="transcript"),
        )
        runners.append(runner)
        surface.bind(create_agent_app(domain, world.service, runner))
        app = create_user_app(domain, world.service, runner, owner)
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://app.test")
        clients.append(client)
        return Rig(world, runner, endpoint, client)

    yield build
    for client in clients:
        await client.aclose()


def create_note(call_id: str, title: str) -> tuple[str, str, dict]:
    return call_id, "chat_create_notes", {"data": {"title": title}}


async def test_a_turn_with_two_tool_calls_completes_and_its_writes_read_back_through_the_api(rig):
    r = rig(
        [
            tool_chunks(create_note("call-a", "Buy tape")),
            tool_chunks(create_note("call-b", "Call Sam"), create_note("call-c", "Book room")),
            text_chunks("Added three notes"),
        ]
    )
    events, ended = await r.turn("add some notes")

    assert (ended.status, ended.error_code) == ("completed", None)
    assert "".join(e.text for e in events if isinstance(e, ReplyDelta)) == "Added three notes"
    finished = [e for e in events if isinstance(e, ToolFinished)]
    assert [(e.call_id, e.status) for e in finished] == [("call-a", "ok"), ("call-b", "ok"), ("call-c", "ok")]
    assert await r.notes_over_http() == ["Buy tape", "Call Sam", "Book room"]
    note = (await r.world.state())["notes"][0]
    actor = (await r.world.service.history("room", r.world.room, SYSTEM, item_id=note["id"]))[-1].actor
    assert (actor.actor_kind, actor.agent_run_id) == (ActorKind.agent, ended.run_id), "attributed to the agent's run"


async def test_each_request_carries_the_tool_results_of_the_one_before(rig):
    r = rig([tool_chunks(create_note("call-a", "Buy tape")), text_chunks("Done")])
    await r.turn("add a note")

    assert len(r.endpoint.bodies) == 2
    first, second = r.endpoint.bodies
    assert first["stream"] is True and first["model"] == "test-model"
    assert "chat_create_notes" in {t["function"]["name"] for t in first["tools"]}
    assert [m["role"] for m in second["messages"]] == ["user", "assistant", "tool"]
    assert second["messages"][1]["tool_calls"][0]["function"]["name"] == "chat_create_notes"
    assert json.loads(second["messages"][1]["tool_calls"][0]["function"]["arguments"]) == {
        "data": {"title": "Buy tape"}
    }
    assert second["messages"][2]["tool_call_id"] == "call-a"
    assert json.loads(second["messages"][2]["content"])


async def test_a_refused_tool_call_reaches_the_model_as_an_error_result_and_the_turn_goes_on(rig):
    forbidden = ("call-a", "chat_create_notes", {"data": {"title": "x", "pinned": True}})
    r = rig([tool_chunks(forbidden), text_chunks("Sorry, I cannot pin")])
    events, ended = await r.turn()

    assert ended.status == "completed"
    assert [e.status for e in events if isinstance(e, ToolFinished)] == ["error"]
    sent_back = json.loads(r.endpoint.bodies[1]["messages"][-1]["content"])
    assert "error" in sent_back
    assert await r.notes_over_http() == []


async def test_arguments_that_are_not_a_json_object_are_an_error_result_not_a_call(rig):
    garbled = [
        {
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "tool_calls": [
                            {"index": 0, "id": "c1", "function": {"name": "chat_get_room", "arguments": "{oops"}}
                        ]
                    },
                }
            ]
        },
        {"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]},
    ]
    r = rig([garbled, text_chunks("Retrying")])
    events, ended = await r.turn()

    assert ended.status == "completed"
    assert [e.status for e in events if isinstance(e, ToolFinished)] == ["error"]
    assert "invalid_arguments" in r.endpoint.bodies[1]["messages"][-1]["content"]


async def test_the_second_turn_sends_the_stored_transcript(rig):
    r = rig([text_chunks("First answer"), text_chunks("Second answer")])
    _, first = await r.turn("first question")
    assert first.conversation_ref
    _, second = await r.turn("second question")

    assert second.conversation_ref == first.conversation_ref, "the ref is carried from the first turn to the second"
    sent = [(m["role"], m["content"]) for m in r.endpoint.bodies[1]["messages"]]
    assert sent == [
        ("user", "first question"),
        ("assistant", "First answer"),
        ("user", "second question"),
    ]
    assert [m["role"] for m in r.endpoint.bodies[0]["messages"]] == ["user"], "the first turn has no history"


async def test_a_failed_turn_leaves_nothing_in_the_transcript_to_resend(rig):
    r = rig([httpx.Response(503, json={}), text_chunks("Back again")])
    _, failed = await r.turn("lost question")
    assert (failed.status, failed.error_code) == ("failed", "agent_unavailable")
    await r.turn("next question")

    assert [m["content"] for m in r.endpoint.bodies[1]["messages"]] == ["next question"]


async def test_a_system_prompt_comes_first_and_actions_are_rendered_as_text(rig):
    r = rig([text_chunks("ok")], system_prompt="You edit rooms.")
    stream = await r.runner.start(
        "room",
        r.world.room,
        OWNER,
        TurnInput.model_validate({"text": "go", "actions": [{"name": "pick", "payload": {"id": 7}}]}),
    )
    await asyncio.wait_for(stream.wait(), TIMEOUT)

    messages = r.endpoint.bodies[0]["messages"]
    assert messages[0] == {"role": "system", "content": "You edit rooms."}
    assert messages[1] == {"role": "user", "content": 'go\n[action pick] {"id": 7}'}


async def test_a_model_that_never_stops_asking_for_tools_ends_the_turn_as_tool_loop_exceeded(rig):
    r = rig([tool_chunks(create_note("call-a", "Again"))], max_tool_rounds=3)
    events, ended = await r.turn()

    assert ended.status == "failed"
    assert [e.code for e in events if isinstance(e, ErrorEvent)] == [AgentErrorCode.tool_loop_exceeded]
    assert len(r.endpoint.bodies) == 3


async def test_the_endpoint_key_is_sent_as_a_bearer_token_only_when_configured(rig):
    keyed = rig([text_chunks("ok")], api_key="sk-test-not-a-real-key")  # pragma: allowlist secret
    await keyed.turn()
    assert keyed.endpoint.requests[0].headers["authorization"] == "Bearer sk-test-not-a-real-key"
    assert "sk-test" not in repr(OpenAICompatibleConfig(base_url=BASE_URL, model="m", api_key="sk-test-x"))

    open_ = rig([text_chunks("ok")])
    await open_.turn()
    assert "authorization" not in open_.endpoint.requests[0].headers


async def test_remote_tools_are_refused_before_any_request(world):
    endpoint = FakeEndpoint([text_chunks("never")])
    agent = OpenAICompatibleAgent(OpenAICompatibleConfig(base_url=BASE_URL, model="m"), transport=endpoint.transport)
    remote = RemoteTools(
        endpoint="http://app.test/mcp", credential="turn-credential-0123456789"
    )  # pragma: allowlist secret

    with pytest.raises(InlineToolsRequiredError):
        await anext(agent.run_turn(conversation_ref=None, turn=TurnInput(text="hi"), tools=remote))
    assert endpoint.requests == []
