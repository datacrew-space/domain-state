"""Test support for agents: a scripted `FakeAgent`, and the plugin contract suite (`agent_kit.testing.pytest_plugin`)."""

from agent_kit.testing.contract import CHECKS, AgentFactory, Check, CheckSkipped
from agent_kit.testing.fake import (
    Callback,
    CallTool,
    FakeAgent,
    FakeAgentError,
    Hang,
    Raise,
    RecordedTurn,
    Scenario,
    Sleep,
    Step,
    ToolScenario,
    fake_agent_factory,
    scripted_reply,
)
from agent_kit.testing.sse import SseConnection, SseError, SseEvent

__all__ = [
    "CHECKS",
    "AgentFactory",
    "CallTool",
    "Callback",
    "Check",
    "CheckSkipped",
    "FakeAgent",
    "FakeAgentError",
    "Hang",
    "Raise",
    "RecordedTurn",
    "Scenario",
    "Sleep",
    "SseConnection",
    "SseError",
    "SseEvent",
    "Step",
    "ToolScenario",
    "fake_agent_factory",
    "scripted_reply",
]
