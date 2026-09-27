"""pytest adapter for the conformance suite: one generated test per section 12 check.

A domain repo's whole conformance test file is an import and one assignment: pass `make_conformance_tests` a
zero-argument `setup` returning `(target, profile)` (target: ASGI app, base URL or `httpx.AsyncClient`) and
bind the result to a `test_*` name. `setup` runs once per check, so each check gets fresh state. Each test runs
its check with `asyncio.run`, so pytest-asyncio is not required; a skipped check is a pytest skip with the
reason, a failed one an assertion carrying the evidence.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from typing import Any

import pytest

from domain_state.testing.conformance import CHECKS, ConformanceProfile, run_check

Setup = Callable[[], tuple[Any, ConformanceProfile]]


def make_conformance_tests(setup: Setup, *, checks: Sequence[str] | None = None) -> Callable[[str], None]:
    """A test function parametrised over the check ids (all thirteen, or `checks`)."""
    selected = [c for c in CHECKS if checks is None or c.id in checks]

    @pytest.mark.parametrize("check_id", [c.id for c in selected], ids=[f"{c.id}-{c.rule}" for c in selected])
    def test_conformance(check_id: str) -> None:
        target, profile = setup()
        result = asyncio.run(run_check(check_id, target, profile))
        if result.skipped:
            pytest.skip(f"{result.id} {result.title}: {result.skipped_reason}")
        assert result.passed, f"{result.id} {result.title} ({result.rule}, {result.level}): {result.evidence}"

    return test_conformance
