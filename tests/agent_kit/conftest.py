"""Fixtures shared by the agent_kit tests: a world on each store, and runners that are closed with their test."""

from __future__ import annotations

import pytest

from agent_kit.turns import TurnRunner
from tests.agent_kit.worlds import World, build_world


@pytest.fixture(params=["memory", "sqlite"])
async def world(request, clock) -> World:
    return await build_world(request.param, clock)


@pytest.fixture
async def runners():
    """Runners made by a test are closed with it, so no turn outlives its test."""
    made: list[TurnRunner] = []
    yield made
    for runner in made:
        await runner.aclose()
