"""The tools of an agent over MCP (streamable HTTP, stateless, JSON responses), under the turn credential.

This is a second serialisation of what the inline tools are, not a second implementation:

- the tools are `AppToolSurface.definitions(role)`, which is `derive_tools` over the served description, so a route
  and its MCP tool cannot drift;
- a call goes to `TurnRunner.run_tool`, which is the inline executor's own path (deadline, stall-watchdog activity)
  and ends in `AppToolSurface.execute`: the app's own route, as the credential's principal;
- the credential is checked once per HTTP request, by `TurnRunner.authenticate`, before the MCP SDK sees the
  request. A refusal is the agent app's own 401, byte for byte (`REFUSED_BODY`).

The endpoint is `{public_url}/{aggregate_type}/{aggregate_id}`, because the credential port verifies a credential
against an aggregate and a harness is given one URL (`remote_endpoint`).
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

import mcp_types as types
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from mcp.server import Server
from mcp.server.context import ServerRequestContext
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from starlette.datastructures import Headers
from starlette.types import Receive, Scope, Send

from agent_kit.http.auth import REFUSED_BODY
from agent_kit.port import AggregateRef, CredentialRefusedError, ToolCall, ToolResult, TurnClaims
from agent_kit.turns import TurnRunner
from domain_state.errors import DependencyUnavailableError
from domain_state.fastapi.errors import envelope_response

logger = logging.getLogger(__name__)

CALL_ID_META_KEY = "space.datacrew.domain-state/call-id"
"""A client may name its own call in `_meta` under this key. Then the call's idempotency key is exactly the inline
one, `{run_id}:{call_id}`: the same id and arguments replay, the same id with other arguments is `idempotency_mismatch`."""
_CALL_ID = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_CLAIMS = "agent_kit.mcp.claims"
"""The scope key the endpoint stores the verified claims under, for the handlers. Only this module sets it."""


class McpConfigError(ValueError):
    """The MCP endpoint cannot be set up as configured."""


class McpClaimsMissingError(RuntimeError):
    """A handler ran for a request the endpoint did not authenticate. A bug: nothing is executed."""


@dataclass(frozen=True)
class McpSettings:
    """What the app decides about its MCP endpoint."""

    public_url: str
    """The URL harnesses reach, as they reach it (behind the reverse proxy): `https://app.example.com/mcp`. A turn is
    handed `{public_url}/{aggregate_type}/{aggregate_id}`. Give the same value to `AppToolSurface(endpoint=...)`."""
    extra_hosts: tuple[str, ...] = ()
    """Further `Host` header values to accept, for a proxy that rewrites the host. `host:*` accepts any port."""
    extra_origins: tuple[str, ...] = ()
    """Further `Origin` header values to accept. A request with no `Origin` (every non-browser client) is accepted."""
    max_request_body_size: int = 1024 * 1024
    allowed_hosts: tuple[str, ...] = field(init=False, default=())
    allowed_origins: tuple[str, ...] = field(init=False, default=())

    def __post_init__(self) -> None:
        parts = urlsplit(self.public_url)
        if parts.scheme not in ("http", "https") or not parts.netloc or "@" in parts.netloc:
            raise McpConfigError("public_url must be an http(s) URL with a host and no credentials")
        if parts.query or parts.fragment:
            raise McpConfigError("public_url must have no query or fragment")
        object.__setattr__(self, "allowed_hosts", (parts.netloc, *self.extra_hosts))
        object.__setattr__(self, "allowed_origins", (f"{parts.scheme}://{parts.netloc}", *self.extra_origins))

    @property
    def route(self) -> str:
        """The route template this endpoint is served at."""
        base = urlsplit(self.public_url).path.rstrip("/")
        return f"{base}/{{aggregate_type}}/{{aggregate_id}}"

    def security(self) -> TransportSecuritySettings:
        """DNS-rebinding protection on: only the public host (and what the app adds) is accepted as `Host`."""
        return TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=list(self.allowed_hosts),
            allowed_origins=list(self.allowed_origins),
        )


def tool_call_id(
    request_id: str | int | None, name: str, arguments: dict[str, Any], meta: dict[str, Any] | None
) -> str:
    """The `call_id` of an MCP tool call, which the surface turns into the idempotency key `{run_id}:{call_id}`.

    MCP has no call id. The JSON-RPC request id is per connection and a stateless client may restart it, so the id
    alone would make two different calls collide: replayed if the same key, refused as `idempotency_mismatch` if the
    arguments differ. So the id is hashed together with the tool name and the canonical arguments:

    - the same request resent (a transport retry: same id, same call) has the same key and replays the first result;
    - another call that happens to reuse an id has another key, runs, and is neither replayed nor refused;
    - the one case this cannot tell apart is a restarted id repeating the identical call inside the same run, which
      replays. A client that cannot accept that names its calls with `CALL_ID_META_KEY`, which wins and is used as is.
    """
    if meta is not None and CALL_ID_META_KEY in meta:
        named = meta[CALL_ID_META_KEY]
        if not isinstance(named, str) or not _CALL_ID.match(named):
            raise ValueError(f"{CALL_ID_META_KEY} must match {_CALL_ID.pattern}")
        return named
    canonical = json.dumps([request_id, name, arguments], sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return "mcp-" + hashlib.sha256(canonical.encode("ascii")).hexdigest()[:32]


def _result(result: ToolResult) -> types.CallToolResult:
    """A tool result on the wire: the same JSON the inline executor returns, as text, with `is_error` carried over."""
    text = json.dumps(result.content, separators=(",", ":"), default=str)
    return types.CallToolResult(content=[types.TextContent(text=text)], is_error=result.is_error)


def _error_result(code: str, message: str) -> types.CallToolResult:
    return _result(ToolResult(content={"error": {"code": code, "message": message}}, is_error=True))


def _claims(ctx: ServerRequestContext[Any, Any]) -> TurnClaims:
    request = ctx.request
    claims = request.scope.get(_CLAIMS) if request is not None else None
    if not isinstance(claims, TurnClaims):
        raise McpClaimsMissingError("a request reached an MCP handler without verified claims")
    return claims


class McpEndpoint:
    """The ASGI app of the endpoint: authenticate, then hand the request to the MCP SDK's stateless transport."""

    def __init__(self, runner: TurnRunner, settings: McpSettings) -> None:
        if runner.tools.endpoint != settings.public_url:
            raise McpConfigError(
                "the tool surface's endpoint must equal McpSettings.public_url, so a remote agent is handed the URL "
                "that is served"
            )
        self.runner = runner
        self.settings = settings
        self.server: Server[Any] = Server("domain-state", on_list_tools=self._list_tools, on_call_tool=self._call_tool)
        self.manager = StreamableHTTPSessionManager(
            self.server,
            json_response=True,
            stateless=True,
            security_settings=settings.security(),
            max_request_body_size=settings.max_request_body_size,
        )

    @asynccontextmanager
    async def run(self) -> AsyncIterator[None]:
        """The SDK's task group, for as long as the app serves. `mount_mcp` adds this to the app's lifespan."""
        async with self.manager.run():
            yield

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            raise McpConfigError(f"the MCP endpoint serves http, not {scope['type']}")
        params = scope["path_params"]
        aggregate = AggregateRef(type=params["aggregate_type"], id=params["aggregate_id"])
        try:
            claims = await self.runner.authenticate(_bearer(Headers(scope=scope)), aggregate=aggregate)
        except CredentialRefusedError:
            await JSONResponse(REFUSED_BODY, status_code=401, headers={"WWW-Authenticate": "Bearer"})(
                scope, receive, send
            )
            return
        except TimeoutError:
            logger.error("the credential of an MCP request could not be checked in time")
            err = DependencyUnavailableError("the credential could not be checked in time")
            await envelope_response(err)(scope, receive, send)
            return
        scope[_CLAIMS] = claims
        await self.manager.handle_request(scope, receive, send)

    async def _list_tools(
        self, ctx: ServerRequestContext[Any, Any], params: types.PaginatedRequestParams | None
    ) -> types.ListToolsResult:
        definitions = self.runner.tools.definitions(_claims(ctx).role)
        return types.ListToolsResult(
            tools=[types.Tool(name=d.name, description=d.description, input_schema=d.parameters) for d in definitions]
        )

    async def _call_tool(
        self, ctx: ServerRequestContext[Any, Any], params: types.CallToolRequestParams
    ) -> types.CallToolResult:
        claims = _claims(ctx)
        arguments = params.arguments or {}
        try:
            call_id = tool_call_id(ctx.request_id, params.name, arguments, dict(ctx.meta) if ctx.meta else None)
        except ValueError as err:
            return _error_result("invalid_arguments", str(err))
        call = ToolCall(call_id=call_id, name=params.name, arguments=arguments)
        return _result(await self.runner.run_tool(claims, call))


def _bearer(headers: Headers) -> str | None:
    scheme, _, token = headers.get("authorization", "").partition(" ")
    return token.strip() if scheme.lower() == "bearer" else None


def mount_mcp(app: FastAPI, runner: TurnRunner, settings: McpSettings) -> McpEndpoint:
    """Serve the MCP endpoint from `app` (the agent app) at `settings.route`, and run the SDK with the app's lifespan.
    Call it before the app starts; the app must run its lifespan (uvicorn does by default)."""
    endpoint = McpEndpoint(runner, settings)
    app.add_route(settings.route, endpoint, include_in_schema=False)
    previous = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[Any]:
        async with previous(application) as state, endpoint.run():
            yield state

    app.router.lifespan_context = lifespan
    return endpoint
