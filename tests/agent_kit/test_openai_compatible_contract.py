"""The inline OpenAI-compatible plugin passes the shared plugin contract suite (issue #46)."""

from __future__ import annotations

from agent_kit.plugins.openai_compatible import OpenAICompatibleAgent, OpenAICompatibleConfig
from agent_kit.testing import Scenario
from agent_kit.testing.pytest_plugin import make_agent_contract_tests
from tests.agent_kit.fake_endpoint import BASE_URL, endpoint_for


def build(scenario: Scenario) -> OpenAICompatibleAgent:
    config = OpenAICompatibleConfig(base_url=BASE_URL, model="test-model", max_tool_rounds=3)
    return OpenAICompatibleAgent(config, transport=endpoint_for(scenario).transport)


test_openai_compatible_passes_the_contract_suite = make_agent_contract_tests(build)
