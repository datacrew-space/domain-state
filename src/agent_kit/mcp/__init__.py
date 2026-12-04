"""The MCP endpoint (contract section 6, "MCP endpoint"). Optional: needs the `agent-kit-mcp` extra (the `mcp`
SDK), and nothing else in `agent_kit` imports this package, so an app that does not enable MCP never loads the SDK."""

from agent_kit.mcp.server import (
    CALL_ID_META_KEY,
    McpConfigError,
    McpEndpoint,
    McpSettings,
    mount_mcp,
    tool_call_id,
)

__all__ = ["CALL_ID_META_KEY", "McpConfigError", "McpEndpoint", "McpSettings", "mount_mcp", "tool_call_id"]
