"""pytest adapter for the plugin contract suite: one generated test per check.

A plugin's whole contract test file is an import and one assignment:

    test_my_plugin_contract = make_agent_contract_tests(lambda scenario: MyPlugin(fake_backend_for(scenario)))

Each test runs its check with `asyncio.run`, so pytest-asyncio is not required.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence

import pytest

from agent_kit.testing.contract import CHECKS, AgentFactory, CheckSkipped


def make_agent_contract_tests(factory: AgentFactory, *, checks: Sequence[str] | None = None) -> Callable[[str], None]:
    """A test function parametrised over the check ids (all of them, or `checks`)."""
    selected = [c for c in CHECKS if checks is None or c.id in checks]
    by_id = {c.id: c for c in selected}

    @pytest.mark.parametrize("check_id", list(by_id), ids=[f"{c.id}-{c.title}" for c in selected])
    def test_agent_contract(check_id: str) -> None:
        check = by_id[check_id]
        try:
            asyncio.run(check.run(factory))
        except CheckSkipped as skipped:
            pytest.skip(f"{check.title}: {skipped}")

    return test_agent_contract
