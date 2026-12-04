"""The letta_channel plugin passes the shared plugin contract suite against a fake channel bridge (issue #47)."""

from __future__ import annotations

import pytest

from agent_kit.plugins.letta_channel import LettaChannelAgent
from agent_kit.testing import Scenario
from agent_kit.testing.pytest_plugin import make_agent_contract_tests
from tests.agent_kit.letta_channel_fake import BRIDGE_TOKEN, TOKEN_ENV, agent_for, channel_for


@pytest.fixture(autouse=True)
def bridge_token(monkeypatch):
    monkeypatch.setenv(TOKEN_ENV, BRIDGE_TOKEN)


def build(scenario: Scenario) -> LettaChannelAgent:
    return agent_for(channel_for(scenario))


test_letta_channel_passes_the_contract_suite = make_agent_contract_tests(build)
