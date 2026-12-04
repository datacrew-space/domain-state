"""A fake channel bridge for the letta_channel plugin tests: the seam's `POST /turn` answered as named SSE events.

Built on the OpenAI fake's mock transport, so it records every request and can hang, stall or cut a stream."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

import httpx

from agent_kit.plugins.letta_channel import LettaChannelAgent, LettaChannelConfig
from agent_kit.port import AgentErrorCode
from agent_kit.testing import Scenario
from tests.agent_kit.fake_endpoint import FakeEndpoint, Raw

BRIDGE_URL = "http://bridge.test:8787"
TOKEN_ENV = "TEST_BRIDGE_TOKEN"
BRIDGE_TOKEN = "bridge-token-for-this-test-0123"  # pragma: allowlist secret


def frame(event: str, data: dict[str, Any]) -> bytes:
    return f"event: {event}\ndata: {json.dumps(data)}\n\n".encode()


def reply_frames(text: str) -> list[bytes]:
    words = text.split(" ")
    tokens = [frame("token", {"delta": w if i == 0 else f" {w}"}) for i, w in enumerate(words)]
    return [b": open\n\n", *tokens, frame("done", {"text": text})]


def stream(*parts: bytes, gap: float = 0.0, hang_after: bool = False) -> Raw:
    return Raw(parts=parts, gap=gap, hang_after=hang_after)


@dataclass
class Channel(FakeEndpoint):
    """A fake bridge. `handed` collects the `(toolEndpoint, toolCredential)` of each request, as the suite asks."""

    handed: list[tuple[str, str]] = field(default_factory=list)

    async def _handle(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.handed.append((body["toolEndpoint"], body["toolCredential"]))
        return await super()._handle(request)


def agent_for(channel: FakeEndpoint, **settings: Any) -> LettaChannelAgent:
    config = LettaChannelConfig(bridge_url=BRIDGE_URL, bridge_token_env=TOKEN_ENV, app_name="demo", **settings)
    return LettaChannelAgent(config, transport=channel.transport)


def channel_for(scenario: Scenario) -> Channel:
    """The fake bridge the contract suite builds the plugin against; what it was handed goes to `scenario.handed`."""
    failure = scenario.failure
    if failure is AgentErrorCode.agent_unavailable:
        channel = Channel([httpx.Response(503)])
    elif failure is AgentErrorCode.agent_rejected:
        channel = Channel([httpx.Response(401)])
    elif failure is not None:
        channel = Channel([stream(frame("error", {"message": "secret detail", "code": failure.value}))])
    else:
        channel = Channel([stream(*reply_frames(scenario.reply), gap=0.02)])
    channel.handed = scenario.handed
    return channel
