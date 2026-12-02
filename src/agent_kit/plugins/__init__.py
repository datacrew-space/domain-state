"""Agent plugins and how an app finds the one its configuration names (contract section 9)."""

from agent_kit.plugins.registry import (
    ENTRY_POINT_GROUP,
    AgentConfigError,
    UnknownAgentError,
    available_agents,
    load_agent,
)

__all__ = ["ENTRY_POINT_GROUP", "AgentConfigError", "UnknownAgentError", "available_agents", "load_agent"]
