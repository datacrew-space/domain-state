"""`AppToolSurface`: the tools of an agent, run through the app's own routes (contract section 6).

`definitions(role)` is `derive_tools` over the app's served OpenAPI description, so a route and its tool cannot
drift. `execute` turns a call into the request that route takes and sends it through ASGI, in this process, under
the turn's verified claims (`agent_kit.inprocess`): the route's dependency builds the principal, the service
decides, and the write is attributed to the agent and the run like any other. There is no per-tool check here.

A retried call is the same request: its idempotency key is `{run_id}:{call_id}`, so the service replays the first
result, or refuses the same key with other arguments as `idempotency_mismatch`.
"""

import asyncio
import json
import logging
from collections.abc import Sequence
from datetime import timedelta
from typing import Any
from urllib.parse import quote, unquote

import httpx
from fastapi import FastAPI

from agent_kit.inprocess import acting_under
from agent_kit.port import ToolCall, ToolDefinition, ToolResult, TurnClaims
from agent_kit.tools.derive import AGGREGATE_ID, DerivedTool, ToolSurfaceError, derive_tools
from domain_state.definition import Domain

logger = logging.getLogger(__name__)

BASE_URL = "http://agent-kit.invalid"


class _UnsafePathError(ValueError):
    """A path argument that is not one plain path segment, so it could name another route."""


def _segment(name: str, value: object) -> str:
    """`value` as one path segment, or `_UnsafePathError`. Empty, `.`, `..`, a slash and a backslash are refused in the raw
    value and in every percent-decoded form of it (an HTTP client collapses dot segments, and the ASGI server
    decodes `%2F`), so the request can only reach the tool's own route."""
    text = str(value)
    seen = text
    for _ in range(4):
        if seen in ("", ".", "..") or "/" in seen or "\\" in seen:
            raise _UnsafePathError(f"argument {name!r} must be a single plain path segment")
        decoded = unquote(seen)
        if decoded == seen:
            return text
        seen = decoded
    raise _UnsafePathError(f"argument {name!r} is over-encoded")


def _matches_template(template: str, raw_path: str) -> bool:
    """Whether `raw_path` has the shape of the route `template`: same segment count, literals equal, every
    placeholder one non-empty segment."""
    want, got = template.split("/"), raw_path.split("/")
    if len(want) != len(got):
        return False
    return all((w.startswith("{") and w.endswith("}") and g != "") or w == g for w, g in zip(want, got, strict=True))


def _error(code: str, message: str, **extra: Any) -> ToolResult:
    return ToolResult(content={"error": {"code": code, "message": message, **extra}}, is_error=True)


class AppToolSurface:
    """The `ToolSurface` the turn runner takes. Build it, build the app (which needs the runner), then `bind` it."""

    def __init__(self, domain: Domain, *, endpoint: str | None = None, timeout: timedelta = timedelta(seconds=30)):
        self.domain = domain
        self.endpoint = endpoint
        """The app's MCP base URL for remote agents (`agent_kit.mcp`); None until the app serves one.
        A remote turn is handed `{endpoint}/{aggregate_type}/{aggregate_id}`."""
        self.timeout = timeout
        self._app: FastAPI | None = None
        self._tools: dict[str, dict[str, DerivedTool]] = {}

    def bind(self, app: FastAPI) -> None:
        """Serve tools from `app`'s routes. Derives the tools of every role at once, so a description that cannot
        become tools fails here, at startup."""
        self._app = app
        self._tools = {}
        spec = app.openapi()
        for role in sorted(self.domain.roles):
            self._tools[role] = {t.definition.name: t for t in derive_tools(spec, role, self.domain)}

    def _for(self, role: str) -> dict[str, DerivedTool]:
        if self._app is None:
            raise ToolSurfaceError("the tool surface is not bound to an app: call bind(app) before running turns")
        return self._tools.get(role, {})

    def definitions(self, role: str) -> Sequence[ToolDefinition]:
        return [t.definition for t in self._for(role).values()]

    async def execute(self, claims: TurnClaims, call: ToolCall) -> ToolResult:
        """Run one call as the claims' principal. Never raises for a refused or failed call."""
        tool = self._for(claims.role).get(call.name)
        if tool is None:
            return _error("unknown_tool", f"there is no tool {call.name!r}")
        problem = self._check(tool, call.arguments)
        if problem is not None:
            return _error("invalid_arguments", problem, tool=call.name)
        try:
            request = self._request(tool, claims, call)
        except _UnsafePathError as exc:
            return _error("invalid_arguments", str(exc), tool=call.name)
        try:
            async with asyncio.timeout(self.timeout.total_seconds()):
                response = await self._send(claims, request)
        except TimeoutError:
            logger.warning("tool %s timed out in run %s", call.name, claims.run_id)
            return _error("tool_timeout", "the tool call timed out")
        return self._result(call, response)

    # --- one call -------------------------------------------------------------------------------

    @staticmethod
    def _check(tool: DerivedTool, arguments: dict[str, Any]) -> str | None:
        unknown = sorted(set(arguments) - tool.arguments)
        if unknown:
            return f"unknown argument(s) {unknown}; the tool takes {sorted(tool.arguments)}"
        missing = [a for a in tool.path_arguments if a not in arguments]
        if missing:
            return f"missing required argument(s) {missing}"
        return None

    @staticmethod
    def _request(tool: DerivedTool, claims: TurnClaims, call: ToolCall) -> httpx.Request:
        path = tool.path.replace(f"{{{AGGREGATE_ID}}}", quote(_segment(AGGREGATE_ID, claims.aggregate_id), safe=""))
        for argument in tool.path_arguments:
            path = path.replace(f"{{{argument}}}", quote(_segment(argument, call.arguments[argument]), safe=""))
        params = {a: call.arguments[a] for a in tool.query_arguments if a in call.arguments}
        headers: dict[str, str] = {}
        body: dict[str, Any] | None = None
        if tool.write:
            headers["Idempotency-Key"] = f"{claims.run_id}:{call.call_id}"
            body = {a: call.arguments[a] for a in tool.body_arguments if a in call.arguments}
        request = httpx.Request(tool.method, BASE_URL + path, params=params, headers=headers, json=body)
        if not _matches_template(tool.path, request.url.raw_path.decode().split("?")[0]):
            logger.error("tool %s built a path that is not its route", tool.definition.name)
            raise _UnsafePathError("the arguments do not form this tool's route")
        return request

    async def _send(self, claims: TurnClaims, request: httpx.Request) -> httpx.Response:
        assert self._app is not None
        transport = httpx.ASGITransport(app=self._app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url=BASE_URL) as client:
            with acting_under(claims):
                return await client.send(request)

    @staticmethod
    def _result(call: ToolCall, response: httpx.Response) -> ToolResult:
        try:
            content = response.json()
        except json.JSONDecodeError:
            content = None
        if response.status_code >= 500 and not (isinstance(content, dict) and "error" in content):
            logger.error("tool %s: the route answered %s", call.name, response.status_code)
            return _error("tool_failed", "the tool failed")
        return ToolResult(content=content, is_error=response.status_code >= 400)
