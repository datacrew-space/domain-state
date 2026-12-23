"""Turn records (`agent_kit.turns.logged`): what is written about a turn, and what never is."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections import Counter
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from agent_kit.plugins.openai_compatible import OpenAICompatibleAgent, OpenAICompatibleConfig
from agent_kit.port import (
    AgentErrorCode,
    AgentUnavailableError,
    Done,
    ErrorEvent,
    InlineTools,
    ToolCall,
    ToolDefinition,
    ToolFinished,
    ToolResult,
    ToolStarted,
    TurnClaims,
    TurnInput,
)
from agent_kit.testing import CallTool, FakeAgent, Raise, scripted_reply
from agent_kit.turns import (
    LoggedAgent,
    LoggedTurnRunner,
    TurnConfig,
    TurnStream,
    Watched,
    classify_model_error,
    error_code_of,
    logged,
    summarize_error_codes,
)
from tests.agent_kit.turn_domain import SYSTEM, NotesSurface
from tests.agent_kit.worlds import World
from tests.conftest import OWNER

TIMEOUT = 5
MARKER = "zzmarkerzz"
"""Stands for text a user or a model wrote: it must be in no record."""
ENDS = ("turn ended", logged.EMPTY_MESSAGE)


@dataclass
class Record:
    level: str
    message: str
    fields: dict[str, Any]
    error: BaseException | None = None
    """Handed to `failure`. A real log takes its type and frames, so it is kept apart from the recorded values."""

    def text(self) -> str:
        return json.dumps({"level": self.level, "message": self.message, "fields": self.fields})


class Capture:
    """A `TurnLog` that keeps what it is given."""

    def __init__(self) -> None:
        self.records: list[Record] = []
        self._written = asyncio.Condition()

    async def emit(self, level: str, message: str, **fields: Any) -> None:
        await self._keep(Record(level, message, fields))

    async def info(self, message: str, **fields: Any) -> None:
        await self.emit("info", message, **fields)

    async def warning(self, message: str, **fields: Any) -> None:
        await self.emit("warning", message, **fields)

    async def error(self, message: str, **fields: Any) -> None:
        await self.emit("error", message, **fields)

    async def failure(self, message: str, error: BaseException, *, level: str = "error", **fields: Any) -> None:
        await self._keep(Record(level, message, fields, error))

    async def _keep(self, record: Record) -> None:
        async with self._written:
            self.records.append(record)
            self._written.notify_all()

    async def wait_for(self, found: Callable[[], bool]) -> None:
        """End records are written after the turn shows as ended, so a test waits for them."""
        async with self._written:
            await asyncio.wait_for(self._written.wait_for(found), TIMEOUT)

    async def end(self) -> Record:
        await self.wait_for(lambda: bool(self.named(*ENDS)))
        [record] = self.named(*ENDS)
        return record

    def named(self, *messages: str) -> list[Record]:
        return [r for r in self.records if r.message in messages]

    def at(self, *levels: str) -> list[Record]:
        return [r for r in self.records if r.level in levels]

    def everything(self) -> str:
        return "\n".join(r.text() for r in self.records)


class BrokenLog(Capture):
    """Keeps what was attempted, then raises."""

    async def _keep(self, record: Record) -> None:
        await super()._keep(record)
        raise OSError(MARKER)


class CodedSurface(NotesSurface):
    """`add_note`, refusing with an `error.code` as the kit's tool surface does."""

    async def execute(self, claims: TurnClaims, call: ToolCall) -> ToolResult:
        if call.name != "add_note":
            return _refusal("unknown_tool")
        if "title" not in call.arguments:
            return _refusal("title_required")
        return await super().execute(claims, call)


def _refusal(code: str) -> ToolResult:
    return ToolResult(content={"error": {"code": code, "message": MARKER}}, is_error=True)


def watch_notes(state: dict[str, Any]) -> Watched:
    return Watched(
        item_ids=frozenset(note["id"] for note in state["notes"]),
        content={name: value for name, value in state.items() if name not in ("runs", "transcript")},
    )


@pytest.fixture
def log() -> Capture:
    return Capture()


def logging_runner(
    runners: list, world: World, agent, log: Capture, watch: logged.Watch = watch_notes
) -> LoggedTurnRunner:
    runner = LoggedTurnRunner(
        world.service,
        agent=LoggedAgent(agent, log),
        credentials=world.credentials,
        tools=CodedSurface(world.service),
        system_principal=SYSTEM,
        config=TurnConfig(),
        records=log,
        watch=watch,
    )
    runners.append(runner)
    return runner


async def start(runner: LoggedTurnRunner, world: World, **kwargs: Any) -> TurnStream:
    return await runner.start("room", world.room, OWNER, TurnInput(text=MARKER), **kwargs)


def adding(title: str = "Buy tape") -> FakeAgent:
    return FakeAgent([CallTool("add_note", {"title": title}), Done(conversation_ref="conv-1")])


# --- start and end --------------------------------------------------------------------------------------


async def test_a_turn_writes_one_start_and_one_end_record(world, runners, log):
    runner = logging_runner(runners, world, adding(), log)

    stream = await start(runner, world)
    end = await log.end()

    [began] = log.named("turn started")
    for record in (began, end):
        assert record.level == "info"
        assert record.fields["aggregate_id"] == world.room
        assert record.fields["run_id"] == stream.run_id
        assert record.fields["user_id"] == OWNER.actor_id
        assert record.fields["agent"] == "fake"
    assert end.message == "turn ended"
    assert end.fields["outcome"] == "completed" and end.fields["error_code"] is None
    assert (end.fields["tool_calls"], end.fields["tool_errors"], end.fields["items_added"]) == (1, 0, 1)
    assert end.fields["tool_error_codes"] is None
    assert end.fields["duration_ms"] >= 0
    assert len(log.records) == 2


async def test_a_turn_that_adds_and_changes_nothing_ends_as_a_warning(world, runners, log):
    runner = logging_runner(runners, world, FakeAgent(scripted_reply(f"In prose: {MARKER}")), log)

    await start(runner, world)
    end = await log.end()

    assert (end.level, end.message) == ("warning", logged.EMPTY_MESSAGE)
    assert end.fields["outcome"] == "completed" and end.fields["items_added"] == 0
    assert log.at("warning", "error") == [end]
    assert MARKER not in log.everything(), "neither the input nor the reply is recorded"


async def test_a_turn_that_changes_the_aggregate_without_adding_an_item_is_not_a_warning(world, runners, log):
    def watch_nothing_added(state: dict[str, Any]) -> Watched:
        return Watched(item_ids=frozenset(), content={"notes": state["notes"]})

    runner = logging_runner(runners, world, adding(), log, watch_nothing_added)

    await start(runner, world)
    end = await log.end()

    assert (end.level, end.message, end.fields["items_added"]) == ("info", "turn ended", 0)


async def test_a_replayed_start_writes_no_second_pair(world, runners, log):
    runner = logging_runner(runners, world, adding(), log)
    op_id = uuid.uuid4().hex

    await start(runner, world, op_id=op_id)
    await log.end()
    again = await start(runner, world, op_id=op_id)
    await runner.aclose()  # waits for any watcher, so a second end record would be written by now

    assert again.replayed
    assert len(log.named("turn started")) == 1 and len(log.named(*ENDS)) == 1


async def test_a_delegation_is_passed_on_to_the_agent(world, runners, log):
    class Delegation:
        async def token(self) -> SecretStr:
            return SecretStr(MARKER)

    agent = adding()
    runner = logging_runner(runners, world, agent, log)

    await start(runner, world, delegation=Delegation())
    await log.end()

    assert agent.calls[0].tools.delegated_token.get_secret_value() == MARKER
    assert MARKER not in log.everything()


# --- refused tool calls ---------------------------------------------------------------------------------


async def test_refused_calls_are_counted_by_tool_and_code(world, runners, log):
    agent = FakeAgent(
        [
            CallTool("add_note", {MARKER: MARKER}, call_id="1"),
            CallTool("add_note", {MARKER: MARKER}, call_id="2"),
            CallTool(f"tool_{MARKER}", {}, call_id="3"),
            # Refused by the plugin itself, so the executor never saw it.
            ToolStarted(call_id="4", name="add_note"),
            ToolFinished(call_id="4", name="add_note", status="error"),
            Done(conversation_ref="conv-1"),
        ]
    )
    runner = logging_runner(runners, world, agent, log)

    await start(runner, world)
    end = await log.end()

    assert (end.fields["tool_calls"], end.fields["tool_errors"]) == (4, 4)
    assert end.fields["tool_error_codes"] == [
        "add_note title_required=2",
        "add_note unknown=1",
        "unknown unknown_tool=1",  # a name that was not offered is model text
    ]
    assert MARKER not in log.everything()


async def test_a_failure_while_reading_a_tool_error_does_not_fail_the_turn(world, runners, log, monkeypatch):
    def broken(result: ToolResult) -> str:
        raise ValueError(MARKER)

    monkeypatch.setattr(logged, "error_code_of", broken)
    runner = logging_runner(runners, world, FakeAgent([CallTool("add_note"), Done(conversation_ref="c")]), log)

    await start(runner, world)
    end = await log.end()

    assert end.fields["outcome"] == "completed"
    assert end.fields["tool_error_codes"] == ["add_note unknown=1"]
    [unread] = log.named("could not read a tool error for the turn record")
    assert unread.level == "warning" and type(unread.error) is ValueError
    assert MARKER not in log.everything()


@pytest.mark.parametrize(
    "content",
    [None, "text", {"error": "text"}, {"detail": [MARKER]}, {"error": {"code": f"Not a code {MARKER}"}}],
)
def test_a_result_without_a_code_shaped_code_counts_as_unknown(content):
    assert error_code_of(ToolResult(content=content, is_error=True)) == "unknown"


def test_the_list_of_error_codes_is_bounded():
    counts = Counter({("add_note", f"code_{n:02}"): 1 for n in range(logged.MAX_ERROR_CODES + 3)})

    lines = summarize_error_codes(counts)

    assert len(lines) == logged.MAX_ERROR_CODES + 1 and lines[-1] == "other=3"


# --- failures -------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("error", "message", "code"),
    [
        (ValueError(MARKER), "agent crashed", "agent_failed"),
        (AgentUnavailableError(MARKER), "model call failed", "agent_unavailable"),
    ],
    ids=["crash", "port-error"],
)
async def test_an_agent_that_raises_is_recorded_by_type_and_never_by_message(world, runners, log, error, message, code):
    runner = logging_runner(runners, world, FakeAgent([Raise(error)]), log)

    await start(runner, world)
    end = await log.end()

    [failed] = log.at("error")
    assert failed.message == message and failed.error is error
    assert failed.fields["error_code"] == code
    assert (end.level, end.fields["outcome"], end.fields["error_code"]) == ("info", "failed", code)
    assert MARKER not in log.everything()


@pytest.mark.parametrize(
    ("script", "status", "code"),
    [
        ([CallTool("add_note", {"title": "Buy tape"}), Done(conversation_ref="c")], "completed", None),
        ([ErrorEvent(code=AgentErrorCode.agent_rejected, message="refused")], "failed", "agent_rejected"),
        ([Raise(AgentUnavailableError(MARKER))], "failed", "agent_unavailable"),
    ],
    ids=["completed", "error-event", "raised"],
)
async def test_a_log_that_raises_does_not_fail_the_turn(world, runners, caplog, script, status, code):
    log = BrokenLog()
    runner = logging_runner(runners, world, FakeAgent(script), log)

    stream = await start(runner, world)
    ended = await asyncio.wait_for(stream.wait(), TIMEOUT)
    end = await log.end()

    assert (ended.status, ended.error_code) == (status, code), "the log's failure did not replace the turn's ending"
    assert (end.fields["outcome"], end.fields["error_code"]) == (status, code)
    await runner.aclose()
    reports = [r.getMessage() for r in caplog.records if "was not written" in r.getMessage()]
    assert len(reports) == len(log.records), "each lost record is reported once"
    assert all(report.endswith("the log raised OSError") for report in reports)
    assert not any(MARKER in report for report in reports)


class HangingLog(Capture):
    """Never finishes writing `hang_on`, and notes that the write was cancelled."""

    def __init__(self, hang_on: str) -> None:
        super().__init__()
        self.hang_on = hang_on
        self.writing = asyncio.Event()
        self.cancelled = False

    async def _keep(self, record: Record) -> None:
        await super()._keep(record)
        if record.message != self.hang_on:
            return
        self.writing.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise


async def _cancel_during_write(task: asyncio.Task, log: HangingLog) -> None:
    await asyncio.wait_for(log.writing.wait(), TIMEOUT)
    task.cancel()
    done, _ = await asyncio.wait({task}, timeout=TIMEOUT)
    assert done and task.cancelled(), "the cancellation was swallowed"
    assert log.cancelled


async def test_cancelling_start_while_its_record_is_written_is_not_swallowed(world, runners):
    log = HangingLog("turn started")
    runner = logging_runner(runners, world, adding(), log)

    await _cancel_during_write(asyncio.create_task(start(runner, world)), log)


async def test_cancelling_the_watcher_while_the_end_record_is_written_is_not_swallowed(world, runners):
    log = HangingLog("turn ended")
    runner = logging_runner(runners, world, adding(), log)

    await start(runner, world)
    [watcher] = runner._watchers
    await _cancel_during_write(watcher, log)


async def test_cancelling_the_agent_while_its_error_is_written_is_not_swallowed():
    log = HangingLog("model call failed")
    agent = LoggedAgent(FakeAgent([ErrorEvent(code=AgentErrorCode.agent_failed, message="failed")]), log)

    async def execute(call: ToolCall) -> ToolResult:
        return ToolResult(content={})

    async def consume() -> None:
        tools = InlineTools(definitions=_definitions(), execute=execute)
        async for _ in agent.run_turn(conversation_ref=None, turn=TurnInput(text="go"), tools=tools):
            pass

    await _cancel_during_write(asyncio.create_task(consume()), log)


# --- which kind of model failure ------------------------------------------------------------------------


def _sse(*chunks: dict[str, Any]) -> httpx.Response:
    return httpx.Response(200, content="".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks).encode())


def _asks_for(name: str, finish: str) -> httpx.Response:
    fragment = {"index": 0, "id": "call-1", "function": {"name": name, "arguments": "{}"}}
    return _sse({"choices": [{"delta": {"tool_calls": [fragment]}, "finish_reason": finish}]})


class _Stream(httpx.AsyncByteStream):
    def __init__(self, then: Callable[[], Any]) -> None:
        self.then = then

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield b'data: {"choices": [{"delta": {"content": "Hel"}}]}\n\n'
        await self.then()


async def _reset() -> None:
    raise httpx.ReadError(MARKER)


async def _quiet() -> None:
    await asyncio.Event().wait()


def _raising(error: Exception) -> Callable[[httpx.Request], httpx.Response]:
    def handler(request: httpx.Request) -> httpx.Response:
        raise error

    return handler


ENDPOINT_FAILURES: list[tuple[str, Callable[[httpx.Request], httpx.Response], dict[str, Any]]] = [
    ("503", lambda r: httpx.Response(503, text=MARKER), {"error_kind": "http_status", "http_status": 503}),
    ("401", lambda r: httpx.Response(401, text=MARKER), {"error_kind": "http_status", "http_status": 401}),
    (
        "refused",
        _raising(httpx.ConnectError(MARKER)),
        {"error_kind": "connection_failed", "transport_error": "ConnectError"},
    ),
    (
        "connect-timeout",
        _raising(httpx.ConnectTimeout(MARKER)),
        {"error_kind": "timeout", "transport_error": "ConnectTimeout"},
    ),
    ("no-answer", _raising(TimeoutError()), {"error_kind": "timeout"}),
    ("quiet", lambda r: httpx.Response(200, stream=_Stream(_quiet)), {"error_kind": "stream_idle_timeout"}),
    (
        "broken",
        lambda r: httpx.Response(200, stream=_Stream(_reset)),
        {"error_kind": "stream_broken", "transport_error": "ReadError"},
    ),
    ("early-end", lambda r: _sse({"choices": []}), {"error_kind": "stream_ended_early"}),
    ("unreadable", lambda r: httpx.Response(200, content=b"data: nonsense\n\n"), {"error_kind": "stream_unreadable"}),
    ("tool-loop", lambda r: _asks_for("add_note", "tool_calls"), {"error_kind": "tool_loop"}),
]


@pytest.mark.parametrize(
    ("handler", "expected"),
    [(handler, expected) for _, handler, expected in ENDPOINT_FAILURES],
    ids=[name for name, _, _ in ENDPOINT_FAILURES],
)
async def test_each_failure_of_the_openai_compatible_plugin_is_named(log, handler, expected):
    config = OpenAICompatibleConfig(base_url="http://model.test/v1", model="m", idle_deadline=0.2, max_tool_rounds=1)
    agent = LoggedAgent(OpenAICompatibleAgent(config, transport=httpx.MockTransport(handler)), log)

    async def execute(call: ToolCall) -> ToolResult:
        return ToolResult(content={})

    tools = InlineTools(definitions=_definitions(), execute=execute)
    async for _ in agent.run_turn(conversation_ref=None, turn=TurnInput(text=MARKER), tools=tools):
        pass

    [failed] = log.records
    assert (failed.level, failed.message) == ("error", "model call failed")
    assert failed.fields["detail"], "the plugin's message is passed to the log, which scrubs it"
    found = {
        name: value for name, value in failed.fields.items() if name in ("error_kind", "http_status", "transport_error")
    }
    assert found == expected
    assert MARKER not in log.everything()


def _definitions() -> Sequence[ToolDefinition]:
    return [ToolDefinition(name="add_note", description="Add a note", parameters={"type": "object"})]


def test_a_message_nobody_wrote_is_unknown():
    assert classify_model_error("something nobody wrote") == {"error_kind": "unknown"}
