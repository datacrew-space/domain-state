"""A plugin is chosen by configuration and discovered by entry point (issue #46)."""

from __future__ import annotations

from importlib.metadata import EntryPoint

import pytest

from agent_kit.plugins import (
    ENTRY_POINT_GROUP,
    AgentConfigError,
    UnknownAgentError,
    available_agents,
    load_agent,
    registry,
)
from agent_kit.plugins.openai_compatible import OpenAICompatibleAgent
from agent_kit.port import Agent
from agent_kit.testing import FakeAgent, scripted_reply

SETTINGS = {"plugin": "openai_compatible", "base_url": "http://endpoint.test/v1", "model": "m"}


def test_the_inline_plugin_is_discovered_by_entry_point_and_is_an_agent():
    assert "openai_compatible" in available_agents()
    agent = load_agent(SETTINGS)
    assert isinstance(agent, OpenAICompatibleAgent) and isinstance(agent, Agent)
    assert (agent.name, agent.stateful, agent.tool_mode) == ("openai_compatible", False, "inline")


def test_settings_other_than_the_plugin_name_configure_the_plugin():
    agent = load_agent({**SETTINGS, "idle_deadline": 9, "max_tool_rounds": 2, "system_prompt": "Be brief."})
    assert (agent.config.idle_deadline, agent.config.max_tool_rounds, agent.config.system_prompt) == (9, 2, "Be brief.")


def test_changing_the_plugin_name_changes_the_agent_with_no_app_code(monkeypatch):
    other = EntryPoint("scripted", f"{__name__}:build_scripted", ENTRY_POINT_GROUP)
    real = registry.entry_points
    monkeypatch.setattr(registry, "entry_points", lambda group: [*real(group=group), other])

    assert isinstance(load_agent({"plugin": "scripted", "reply": "hi"}), FakeAgent)
    assert isinstance(load_agent(SETTINGS), OpenAICompatibleAgent)


def build_scripted(settings):
    return FakeAgent(scripted_reply(settings["reply"]))


def test_an_unknown_plugin_names_the_ones_that_are_installed():
    with pytest.raises(UnknownAgentError, match="openai_compatible"):
        load_agent({"plugin": "no_such_plugin"})


@pytest.mark.parametrize("settings", [{}, {"plugin": ""}, {"plugin": 7}])
def test_settings_that_name_no_plugin_are_refused(settings):
    with pytest.raises(AgentConfigError, match="plugin"):
        load_agent(settings)


def test_two_packages_claiming_one_name_is_an_error_not_a_silent_pick(monkeypatch):
    clash = EntryPoint("openai_compatible", "elsewhere:build", ENTRY_POINT_GROUP)
    real = registry.entry_points
    monkeypatch.setattr(registry, "entry_points", lambda group: [*real(group=group), clash])
    with pytest.raises(AgentConfigError, match="two installed packages"):
        available_agents()


def test_invalid_settings_are_refused_without_repeating_a_value():
    secret = "sk-this-must-not-be-echoed"  # pragma: allowlist secret
    with pytest.raises(AgentConfigError) as raised:
        load_agent({**SETTINGS, "api_key": secret, "idle_deadline": -1, "surprise": secret})
    message = str(raised.value)
    assert "idle_deadline" in message and "surprise" in message
    assert secret not in message
