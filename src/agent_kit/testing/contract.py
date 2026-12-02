"""The plugin contract checks (contract section 7). Each check builds the plugin from a `Scenario` and drives it
through the port exactly as the turn module does."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from pydantic import SecretStr

from agent_kit.port import (
    TERMINAL_EVENTS,
    Agent,
    AgentErrorCode,
    AgentEvent,
    Done,
    ErrorEvent,
    InlineTools,
    RemoteTools,
    ReplyDelta,
    ToolCall,
    ToolDefinition,
    ToolFinished,
    ToolResult,
    ToolStarted,
    TurnInput,
)
from agent_kit.testing.fake import Scenario, ToolScenario

AgentFactory = Callable[[Scenario], Agent]

ENDPOINT = "http://app.test/mcp"
SECRET = "contract-suite-credential-0123456789"  # pragma: allowlist secret - a fixed test value
CLOSE_DEADLINE = 1.0


class CheckSkipped(Exception):
    """The check does not apply to this plugin (for example a tool check on a remote plugin)."""


@dataclass
class _Turn:
    events: list[AgentEvent]
    calls: list[ToolCall]


def _tools(agent: Agent, calls: list[ToolCall], *, is_error: bool = False):
    if agent.tool_mode == "remote":
        return RemoteTools(endpoint=ENDPOINT, credential=SecretStr(SECRET))

    async def execute(call: ToolCall) -> ToolResult:
        calls.append(call)
        return ToolResult(content={"error": "refused"} if is_error else {"ok": True}, is_error=is_error)

    return InlineTools(definitions=[ToolDefinition(name="lookup")], execute=execute)


async def _run(agent: Agent, *, ref: str | None = None, text: str = "hello", is_error: bool = False) -> _Turn:
    calls: list[ToolCall] = []
    events = [
        event
        async for event in agent.run_turn(
            conversation_ref=ref, turn=TurnInput(text=text), tools=_tools(agent, calls, is_error=is_error)
        )
    ]
    return _Turn(events, calls)


def _only_terminal_last(events: list[AgentEvent]) -> None:
    terminals = [i for i, e in enumerate(events) if isinstance(e, TERMINAL_EVENTS)]
    assert terminals == [len(events) - 1], f"expected exactly one terminal event, last; got {[e.type for e in events]}"


async def exactly_one_terminal_event_last(factory: AgentFactory) -> str:
    turn = await _run(factory(Scenario()))
    _only_terminal_last(turn.events)
    failing = await _run(factory(Scenario(failure=AgentErrorCode.agent_unavailable)))
    _only_terminal_last(failing.events)
    return f"{len(turn.events)} events, one terminal"


async def reply_reassembles(factory: AgentFactory) -> str:
    scenario = Scenario(reply="one two  three")
    turn = await _run(factory(scenario))
    text = "".join(e.text for e in turn.events if isinstance(e, ReplyDelta))
    assert text == scenario.reply, f"deltas gave {text!r}, expected {scenario.reply!r}"
    return "deltas reassemble"


async def done_ref_is_accepted_next_turn(factory: AgentFactory) -> str:
    scenario = Scenario(conversation_ref="conv-42")
    agent = factory(scenario)
    first = await _run(agent)
    done = first.events[-1]
    assert isinstance(done, Done) and done.conversation_ref, "the first turn must end in Done with a ref"
    second = await _run(factory(scenario), ref=done.conversation_ref)
    assert isinstance(second.events[-1], Done), f"the ref was refused: {second.events[-1]}"
    return f"ref {done.conversation_ref!r} accepted"


async def inline_tools_are_bracketed(factory: AgentFactory) -> str:
    probe = factory(Scenario())
    if probe.tool_mode != "inline":
        raise CheckSkipped("remote plugin")
    tool = ToolScenario(name="lookup", arguments={"query": "kitchen"})
    for is_error in (False, True):
        turn = await _run(factory(Scenario(tool=tool)), is_error=is_error)
        assert [(c.name, c.arguments) for c in turn.calls] == [(tool.name, tool.arguments)], (
            f"executor saw {turn.calls}"
        )
        started = [e for e in turn.events if isinstance(e, ToolStarted)]
        finished = [e for e in turn.events if isinstance(e, ToolFinished)]
        assert len(started) == len(finished) == 1 and started[0].call_id == finished[0].call_id
        assert started[0].name == finished[0].name == tool.name
        assert finished[0].status == ("error" if is_error else "ok")
        assert turn.events.index(started[0]) < turn.events.index(finished[0])
        assert isinstance(turn.events[-1], Done), "the turn must continue to Done after a tool result"
    return "tool calls bracketed; an error result keeps the turn going"


async def remote_tools_are_handed_over_unchanged(factory: AgentFactory) -> str:
    if factory(Scenario()).tool_mode != "remote":
        raise CheckSkipped("inline plugin")
    scenario = Scenario()
    await _run(factory(scenario))
    assert scenario.handed == [(ENDPOINT, SECRET)], f"backend was handed {len(scenario.handed)} credentials"
    return "endpoint and credential unchanged"


async def backend_failure_is_a_named_error(factory: AgentFactory) -> str:
    for code in AgentErrorCode:
        if code is AgentErrorCode.agent_failed:
            continue
        turn = await _run(factory(Scenario(failure=code)))
        last = turn.events[-1]
        assert isinstance(last, ErrorEvent) and last.code is code, f"expected error {code}, got {last}"
    return "failures surface as named error events"


async def credential_never_appears(factory: AgentFactory) -> str:
    scenario = Scenario(tool=ToolScenario())
    agent = factory(scenario)
    turn = await _run(agent)
    dump = json.dumps([e.model_dump(mode="json") for e in turn.events]) + repr(turn.events)
    assert SECRET not in dump, "an event carried the credential"
    assert SECRET not in repr(agent), "the plugin's repr carries the credential"
    return "no event or repr carries the credential"


async def closing_early_returns_promptly(factory: AgentFactory) -> str:
    agent = factory(Scenario(reply="a b c d e f"))
    stream = agent.run_turn(conversation_ref=None, turn=TurnInput(text="hi"), tools=_tools(agent, []))
    await anext(stream)
    await asyncio.wait_for(stream.aclose(), CLOSE_DEADLINE)  # type: ignore[attr-defined]
    return "closed within the deadline"


@dataclass(frozen=True)
class Check:
    id: str
    title: str
    run: Callable[[AgentFactory], Awaitable[str]]


CHECKS: tuple[Check, ...] = (
    Check("terminal", "exactly one terminal event, last", exactly_one_terminal_event_last),
    Check("reply", "reply deltas reassemble", reply_reassembles),
    Check("ref", "Done's ref is accepted on the next turn", done_ref_is_accepted_next_turn),
    Check("inline_tools", "inline tool calls are bracketed", inline_tools_are_bracketed),
    Check("remote_tools", "remote tools are handed over unchanged", remote_tools_are_handed_over_unchanged),
    Check("failure", "backend failure is a named error", backend_failure_is_a_named_error),
    Check("secret", "the credential never appears", credential_never_appears),
    Check("close", "closing early returns promptly", closing_early_returns_promptly),
)
