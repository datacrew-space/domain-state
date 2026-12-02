"""The turn's credential is absent from every request sent to the endpoint (issue #46, contract section 3)."""

from __future__ import annotations

import asyncio

import pytest

from agent_kit.http import create_agent_app
from agent_kit.plugins.openai_compatible import InlineToolsRequiredError, OpenAICompatibleAgent, OpenAICompatibleConfig
from agent_kit.port import RemoteTools, TurnCredential, TurnInput
from agent_kit.tools import AppToolSurface
from agent_kit.turns import TurnConfig, TurnRunner
from tests.agent_kit.fake_endpoint import BASE_URL, FakeEndpoint, text_chunks, tool_chunks
from tests.agent_kit.turn_domain import SYSTEM, domain
from tests.agent_kit.worlds import KEY
from tests.conftest import OWNER

TIMEOUT = 5
ENDPOINT_KEY = "sk-endpoint-key-for-this-test"  # pragma: allowlist secret
FORWARDABLE = "turn-credential-0123456789"  # pragma: allowlist secret


class SpyingCredentials:
    """The world's credential port, remembering every credential it minted."""

    def __init__(self, inner) -> None:
        self.inner = inner
        self.minted: list[TurnCredential] = []

    async def mint(self, *args, **kwargs) -> TurnCredential:
        credential = await self.inner.mint(*args, **kwargs)
        self.minted.append(credential)
        return credential

    async def verify(self, *args, **kwargs):
        return await self.inner.verify(*args, **kwargs)


def leaked(token: str, haystack: str) -> list[str]:
    """The token, and each dot-separated part of it, that appears in `haystack`."""
    return [piece for piece in (token, *token.split(".")) if len(piece) >= 8 and piece in haystack]


def test_the_leak_check_finds_a_token_and_a_part_of_it():
    token = "ak1.payloadpayload.signaturesignature"  # pragma: allowlist secret
    assert leaked(token, "x " + token) == [token, "payloadpayload", "signaturesignature"]
    assert leaked(token, "Authorization: Bearer signaturesignature") == ["signaturesignature"]
    assert leaked(token, "nothing here") == []


def runner_for(world, runners, agent, credentials) -> TurnRunner:
    surface = AppToolSurface(domain)
    runner = TurnRunner(
        world.service,
        agent=agent,
        credentials=credentials,
        tools=surface,
        system_principal=SYSTEM,
        config=TurnConfig(transcript_collection="transcript"),
    )
    runners.append(runner)
    surface.bind(create_agent_app(domain, world.service, runner))
    return runner


async def test_no_request_to_the_endpoint_carries_the_turns_credential(world, runners):
    endpoint = FakeEndpoint(
        [
            tool_chunks(("call-a", "chat_create_notes", {"data": {"title": "One"}})),
            tool_chunks(("call-b", "chat_get_room", {})),
            text_chunks("Done"),
        ]
    )
    config = OpenAICompatibleConfig(base_url=BASE_URL, model="m", api_key=ENDPOINT_KEY)
    credentials = SpyingCredentials(world.credentials)
    runner = runner_for(world, runners, OpenAICompatibleAgent(config, transport=endpoint.transport), credentials)

    stream = await runner.start("room", world.room, OWNER, TurnInput(text="note it"))
    events = [e async for e in stream]
    ended = await asyncio.wait_for(stream.wait(), TIMEOUT)

    assert ended.status == "completed"
    [credential] = credentials.minted
    token = credential.token.get_secret_value()
    assert len(endpoint.requests) == 3, "the tool loop ran, so tool results were sent back too"
    sent = endpoint.everything_sent()
    assert leaked(token, sent) == []
    assert KEY.get_secret_value() not in sent
    relayed = "".join(e.model_dump_json() for e in events)
    assert leaked(token, relayed) == [] and ENDPOINT_KEY not in relayed
    assert endpoint.requests[0].headers["authorization"] == f"Bearer {ENDPOINT_KEY}", "only the endpoint's own key"


async def test_a_plugin_is_handed_definitions_and_an_executor_and_nothing_to_read_the_credential_from(world, runners):
    seen = []

    class Recording(OpenAICompatibleAgent):
        async def run_turn(self, **kwargs):
            seen.append(kwargs["tools"])
            async for event in super().run_turn(**kwargs):
                yield event

    endpoint = FakeEndpoint([text_chunks("ok")])
    credentials = SpyingCredentials(world.credentials)
    agent = Recording(OpenAICompatibleConfig(base_url=BASE_URL, model="m"), transport=endpoint.transport)
    runner = runner_for(world, runners, agent, credentials)
    stream = await runner.start("room", world.room, OWNER, TurnInput(text="hi"))
    await asyncio.wait_for(stream.wait(), TIMEOUT)

    [tools] = seen
    assert tools.mode == "inline"
    shown = repr(tools) + repr([d.model_dump() for d in tools.definitions])
    assert leaked(credentials.minted[0].token.get_secret_value(), shown) == []


async def test_a_plugin_given_a_credential_to_forward_refuses_it_and_sends_nothing():
    endpoint = FakeEndpoint([text_chunks("never")])
    agent = OpenAICompatibleAgent(OpenAICompatibleConfig(base_url=BASE_URL, model="m"), transport=endpoint.transport)
    remote = RemoteTools(endpoint="http://app.test/mcp", credential=FORWARDABLE)

    with pytest.raises(InlineToolsRequiredError) as raised:
        await anext(agent.run_turn(conversation_ref=None, turn=TurnInput(text="hi"), tools=remote))

    assert endpoint.requests == []
    assert FORWARDABLE not in str(raised.value)
