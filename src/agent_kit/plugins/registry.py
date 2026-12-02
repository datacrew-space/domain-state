"""Plugin discovery: a plugin is an entry point in the group `agent_kit.agents` that builds an `Agent` from settings,
and configuration picks one by name. The app imports no plugin module by name."""

from __future__ import annotations

from collections.abc import Mapping
from importlib.metadata import EntryPoint, entry_points
from typing import Any

from agent_kit.port import Agent

ENTRY_POINT_GROUP = "agent_kit.agents"
PLUGIN_KEY = "plugin"


class AgentConfigError(ValueError):
    """The agent settings cannot build a plugin. The message never repeats a setting's value: a value may be a key."""


class UnknownAgentError(AgentConfigError):
    """The settings name a plugin that no installed package provides."""


def available_agents() -> dict[str, EntryPoint]:
    """The installed plugins by name. A name two packages claim is an error, not a silent pick."""
    found: dict[str, EntryPoint] = {}
    for entry in entry_points(group=ENTRY_POINT_GROUP):
        if entry.name in found and found[entry.name].value != entry.value:
            raise AgentConfigError(f"two installed packages provide the agent plugin {entry.name!r}")
        found[entry.name] = entry
    return found


def load_agent(settings: Mapping[str, Any]) -> Agent:
    """Build the plugin `settings["plugin"]` names, passing it every other setting.

    Configuration chooses the agent; changing it changes no app code."""
    name = settings.get(PLUGIN_KEY)
    if not isinstance(name, str) or not name:
        raise AgentConfigError(f"the agent settings need a {PLUGIN_KEY!r} naming an installed plugin")
    plugins = available_agents()
    if name not in plugins:
        raise UnknownAgentError(f"no agent plugin named {name!r}; installed: {sorted(plugins)}")
    build = plugins[name].load()
    return build({key: value for key, value in settings.items() if key != PLUGIN_KEY})
