"""Tools run through the app's own routes, in process, as the agent (issue #44, contract section 6)."""

from __future__ import annotations

import asyncio
from datetime import timedelta

import httpx
import pytest

from agent_kit.http import create_agent_app
from agent_kit.inprocess import current_claims
from agent_kit.port import AggregateRef, Done, ToolCall, TurnClaims, TurnInput
from agent_kit.testing import CallTool, FakeAgent
from agent_kit.tools import AppToolSurface, ToolSurfaceError, derive_tools
from agent_kit.tools.surface import _matches_template
from agent_kit.turns import TurnRunner
from domain_state.types import ActorKind
from tests.agent_kit.turn_domain import SYSTEM, domain
from tests.agent_kit.worlds import World
from tests.conftest import OWNER

TIMEOUT = 5
ROLE = "agent:author"


class Rig:
    """A runner whose tools are the app's own routes."""

    def __init__(self, world: World, runners: list[TurnRunner], agent: FakeAgent, **surface) -> None:
        self.world = world
        self.surface = AppToolSurface(domain, **surface)
        self.runner = TurnRunner(
            world.service,
            agent=agent,
            credentials=world.credentials,
            tools=self.surface,
            system_principal=SYSTEM,
        )
        runners.append(self.runner)
        self.app = create_agent_app(domain, world.service, self.runner)
        self.surface.bind(self.app)

    async def claims(self, run_id: str = "run-direct") -> TurnClaims:
        credential = await self.world.credentials.mint(
            OWNER, AggregateRef(type="room", id=self.world.room), run_id, timedelta(minutes=5)
        )
        return credential.claims


@pytest.fixture
def rig(world, runners):
    def build(agent: FakeAgent | None = None, **surface) -> Rig:
        return Rig(world, runners, agent or FakeAgent([Done(conversation_ref="c")]), **surface)

    return build


async def run_turn(rig: Rig) -> str:
    stream = await rig.runner.start("room", rig.world.room, OWNER, TurnInput(text="go"))
    await asyncio.wait_for(stream.wait(), TIMEOUT)
    return stream.run_id


def call(name: str, call_id: str = "c-1", **arguments) -> ToolCall:
    return ToolCall(call_id=call_id, name=name, arguments=arguments)


async def test_the_definitions_are_the_ones_derived_from_the_apps_served_description(rig):
    rig = rig()
    served = {t.definition.name: t.definition for t in derive_tools(rig.app.openapi(), ROLE, domain)}
    offered = {d.name: d for d in rig.surface.definitions(ROLE)}
    assert offered == served
    assert "chat_create_notes" in offered
    assert "chat_clear_notes_room" not in offered, "owner only"


async def test_an_unbound_surface_says_so_instead_of_offering_nothing():
    surface = AppToolSurface(domain)
    with pytest.raises(ToolSurfaceError, match="bind"):
        surface.definitions(ROLE)


async def test_a_tool_call_writes_through_the_route_attributed_to_the_agent_and_the_run(world, runners):
    agent = FakeAgent([CallTool("chat_create_notes", {"data": {"title": "Buy tape"}}), Done(conversation_ref="c")])
    rig = Rig(world, runners, agent)
    run_id = await run_turn(rig)

    [result] = agent.tool_results
    assert not result.is_error, result.content
    [note] = (await world.state())["notes"]
    assert note["title"] == "Buy tape"
    frames = await world.service.history("room", world.room, SYSTEM, item_id=note["id"])
    actor = frames[-1].actor
    assert (actor.actor_kind, actor.agent_run_id) == (ActorKind.agent, run_id)
    assert actor.actor_id == "agent-kit"


async def test_the_route_still_enforces_what_the_role_may_write(world, runners):
    """The surface never offers `pinned`, but a model can still send it inside `data`: the route refuses it."""
    agent = FakeAgent(
        [CallTool("chat_create_notes", {"data": {"title": "x", "pinned": True}}), Done(conversation_ref="c")]
    )
    rig = Rig(world, runners, agent)
    await run_turn(rig)
    [result] = agent.tool_results
    assert result.is_error
    assert result.content["error"]["code"] == "field_not_writable"
    assert (await world.state())["notes"] == []


async def test_a_retried_call_has_the_effect_of_the_first(world, runners):
    step = CallTool("chat_create_notes", {"data": {"title": "Once"}}, call_id="same-call")
    agent = FakeAgent([step, step, Done(conversation_ref="c")])
    rig = Rig(world, runners, agent)
    await run_turn(rig)

    first, second = agent.tool_results
    assert not first.is_error and not second.is_error
    assert first.content["changed"] == second.content["changed"], "the retry returns the stored result"
    assert [n["title"] for n in (await world.state())["notes"]] == ["Once"], "and wrote nothing more"


async def test_two_calls_with_different_ids_are_two_effects(world, runners):
    agent = FakeAgent(
        [
            CallTool("chat_create_notes", {"data": {"title": "One"}}, call_id="a"),
            CallTool("chat_create_notes", {"data": {"title": "One"}}, call_id="b"),
            Done(conversation_ref="c"),
        ]
    )
    await run_turn(Rig(world, runners, agent))
    assert [n["title"] for n in (await world.state())["notes"]] == ["One", "One"]


async def test_a_call_id_reused_with_other_arguments_is_an_error_result_and_writes_nothing_more(world, runners):
    agent = FakeAgent(
        [
            CallTool("chat_create_notes", {"data": {"title": "First"}}, call_id="reused"),
            CallTool("chat_create_notes", {"data": {"title": "Second"}}, call_id="reused"),
            Done(conversation_ref="c"),
        ]
    )
    await run_turn(Rig(world, runners, agent))
    first, second = agent.tool_results
    assert not first.is_error
    assert second.is_error
    assert second.content["error"]["code"] == "idempotency_mismatch"
    assert [n["title"] for n in (await world.state())["notes"]] == ["First"]


async def test_a_read_tool_returns_what_the_route_returns(rig):
    rig = rig()
    result = await rig.surface.execute(await rig.claims(), call("chat_get_room"))
    assert not result.is_error
    assert result.content["aggregate"]["title"] == "Planning"


async def test_path_arguments_address_an_item(rig):
    rig = rig()
    claims = await rig.claims()
    created = await rig.surface.execute(claims, call("chat_create_notes", "c-1", data={"title": "Draft"}))
    note_id = created.content["changed"][0]["id"]
    updated = await rig.surface.execute(
        claims,
        call(
            "chat_update_notes",
            "c-2",
            item_id=note_id,
            patch={"body": "Fuller text"},
            base_version=created.content["version"],
        ),
    )
    assert not updated.is_error, updated.content
    [note] = (await rig.world.state())["notes"]
    assert (note["id"], note["body"]) == (note_id, "Fuller text")
    assert await _item_path_is_escaped(rig, claims)


async def _item_path_is_escaped(rig: Rig, claims: TurnClaims) -> bool:
    result = await rig.surface.execute(claims, call("chat_get_notes", "c-3", item_id="../../x"))
    return result.is_error and result.content["error"]["code"] == "invalid_arguments"


BAD_PATH_VALUES = [
    "",
    ".",
    "..",
    "/",
    "\\",
    "a/b",
    r"a\b",
    "../../x",
    "x/move",
    "%2e%2e",
    "%2E%2E",
    "%2e",
    "%2f",
    "%2F",
    "..%2f",
    "%5c",
    "%252e%252e",
    "%252F",
]


@pytest.mark.parametrize("value", BAD_PATH_VALUES)
async def test_a_path_argument_that_could_name_another_route_is_refused_before_any_request(rig, value):
    """B2: `..` was collapsed by the HTTP client, so `chat_update_notes` with item_id `..` became a PATCH of the
    room itself, a different operation than the tool chosen. Every path argument is one plain path segment."""
    rig = rig()
    claims = await rig.claims()
    version = (await rig.world.service.get("room", rig.world.room, SYSTEM)).version
    for name, arguments in (
        ("chat_update_notes", {"patch": {"title": "HIJACK"}, "base_version": version}),
        ("chat_get_notes", {}),
    ):
        result = await rig.surface.execute(claims, call(name, item_id=value, **arguments))
        assert result.is_error, (name, result.content)
        assert result.content["error"]["code"] == "invalid_arguments", (name, result.content)
    assert (await rig.world.state())["title"] == "Planning"


async def test_an_aggregate_id_that_could_name_another_route_is_refused_too(rig):
    rig = rig()
    claims = (await rig.claims()).model_copy(update={"aggregate_id": ".."})
    result = await rig.surface.execute(claims, call("chat_create_notes", data={"title": "x"}))
    assert result.is_error
    assert result.content["error"]["code"] == "invalid_arguments"
    assert (await rig.world.state())["notes"] == []


async def test_a_plain_id_still_reaches_its_own_route(rig):
    rig = rig()
    claims = await rig.claims()
    created = await rig.surface.execute(claims, call("chat_create_notes", "c-1", data={"title": "x"}))
    [note] = (await rig.world.state())["notes"]
    got = await rig.surface.execute(claims, call("chat_get_notes", "c-2", item_id=note["id"]))
    assert not got.is_error, got.content
    assert not created.is_error


@pytest.mark.parametrize(
    ("name", "arguments", "code"),
    [
        ("chat_no_such_tool", {}, "unknown_tool"),
        ("chat_clear_notes_room", {}, "unknown_tool"),
        ("chat_batch_room", {"ops": []}, "unknown_tool"),
        ("chat_create_room", {"data": {"title": "x"}}, "unknown_tool"),
        ("chat_get_room", {"aggregate_id": "another-room"}, "invalid_arguments"),
        ("chat_create_notes", {"data": {"title": "x"}, "op_id": "mine"}, "invalid_arguments"),
        ("chat_create_notes", {"data": {"title": "x"}, "unknown": 1}, "invalid_arguments"),
        ("chat_update_notes", {"patch": {"body": "x"}}, "invalid_arguments"),
    ],
)
async def test_a_call_to_something_not_offered_is_an_error_result_and_writes_nothing(rig, name, arguments, code):
    rig = rig()
    result = await rig.surface.execute(await rig.claims(), call(name, **arguments))
    assert result.is_error
    assert result.content["error"]["code"] == code
    state = await rig.world.state()
    assert state["notes"] == [] and state["title"] == "Planning"


async def test_the_aggregate_is_the_credentials_never_the_models(world, runners):
    other = await world.another_room("Other room")
    rig = Rig(world, runners, FakeAgent([Done(conversation_ref="c")]))
    claims = await rig.claims()
    await rig.surface.execute(claims, call("chat_create_notes", data={"title": "Here"}))
    assert [n["title"] for n in (await world.state())["notes"]] == ["Here"]
    elsewhere = (await world.service.get("room", other, SYSTEM)).aggregate
    assert elsewhere["notes"] == []


async def test_the_claims_apply_only_inside_the_call(rig):
    rig = rig()
    await rig.surface.execute(await rig.claims(), call("chat_get_room"))
    assert current_claims() is None
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=rig.app), base_url="http://app.test") as client:
        response = await client.get(f"/rooms/{rig.world.room}")
    assert response.status_code == 401, "a network request does not inherit them"


async def test_a_call_that_outlasts_the_surface_deadline_is_an_error_result(rig, monkeypatch):
    rig = rig(timeout=timedelta(milliseconds=50))
    original = rig.world.service.get

    async def slow(*args, **kwargs):
        await asyncio.sleep(1)
        return await original(*args, **kwargs)

    monkeypatch.setattr(rig.world.service, "get", slow)
    result = await rig.surface.execute(await rig.claims(), call("chat_get_room"))
    assert result.is_error
    assert result.content["error"]["code"] == "tool_timeout"


async def test_a_bug_in_a_route_is_an_error_result_not_a_crash(rig, monkeypatch):
    rig = rig()

    async def broken(*args, **kwargs):
        raise RuntimeError("boom with a secret detail")

    monkeypatch.setattr(rig.world.service, "get", broken)
    result = await rig.surface.execute(await rig.claims(), call("chat_get_room"))
    assert result.is_error
    assert "boom" not in str(result.content)


@pytest.mark.parametrize(
    ("template", "raw_path", "matches"),
    [
        ("/rooms/{aggregate_id}/notes/{note_id}", "/rooms/r1/notes/n1", True),
        ("/rooms/{aggregate_id}/notes/{note_id}", "/rooms/r1/notes/n1/extra", False),  # one segment more
        ("/rooms/{aggregate_id}/notes/{note_id}", "/rooms/r1/notes", False),  # one segment fewer
        ("/rooms/{aggregate_id}/notes/{note_id}", "/rooms//notes/n1", False),  # a placeholder is not empty
        ("/rooms/{aggregate_id}/notes/{note_id}", "/rooms/r1/other/n1", False),  # a literal is not another route's
        ("/rooms/{aggregate_id}", "/rooms/a/b", False),  # a slash that survived makes two segments
    ],
)
def test_the_built_path_must_have_the_shape_of_the_route(template, raw_path, matches):
    """F2: the second layer behind `_segment`. Through `_request` its refusals cannot be reached on their own
    (`quote` encodes what `_segment` lets through), so the shape check is exercised directly."""
    assert _matches_template(template, raw_path) is matches
