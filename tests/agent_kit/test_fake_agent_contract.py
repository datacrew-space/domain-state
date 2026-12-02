"""The plugin contract suite, run against the `FakeAgent` in each mode: the suite's own acceptance test."""

from __future__ import annotations

import pytest

from agent_kit.port import AgentErrorCode, Done, ErrorEvent
from agent_kit.testing import CHECKS, FakeAgent, Scenario, fake_agent_factory, scripted_reply
from agent_kit.testing.contract import (
    CheckSkipped,
    backend_failure_is_a_named_error,
    exactly_one_terminal_event_last,
    remote_tools_are_handed_over_unchanged,
)
from agent_kit.testing.pytest_plugin import make_agent_contract_tests

test_inline_stateful_fake_passes = make_agent_contract_tests(fake_agent_factory(stateful=True, tool_mode="inline"))
test_inline_stateless_fake_passes = make_agent_contract_tests(fake_agent_factory(stateful=False, tool_mode="inline"))
test_remote_fake_passes = make_agent_contract_tests(fake_agent_factory(stateful=True, tool_mode="remote"))


def test_every_check_is_selectable_by_id():
    assert len({c.id for c in CHECKS}) == len(CHECKS)
    only = make_agent_contract_tests(fake_agent_factory(), checks=["terminal"])
    only("terminal")


async def test_the_suite_catches_a_plugin_that_yields_after_its_terminal_event():
    def broken(scenario: Scenario) -> FakeAgent:
        return FakeAgent([*scripted_reply("hi"), Done(conversation_ref="again")])

    with pytest.raises(AssertionError, match="exactly one terminal"):
        await exactly_one_terminal_event_last(broken)


async def test_the_suite_catches_a_plugin_that_hides_a_failure():
    def swallowing(scenario: Scenario) -> FakeAgent:
        return FakeAgent([ErrorEvent(code=AgentErrorCode.agent_failed, message="x")])

    with pytest.raises(AssertionError):
        await backend_failure_is_a_named_error(swallowing)


async def test_a_check_that_does_not_apply_is_skipped_not_passed():
    with pytest.raises(CheckSkipped):
        await remote_tools_are_handed_over_unchanged(fake_agent_factory(tool_mode="inline"))
