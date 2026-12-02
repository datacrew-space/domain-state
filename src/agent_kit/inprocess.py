"""The claims an in-process tool call acts under (contract section 6, "Tool execution").

A tool call runs the app's own route through ASGI, in this process. There is no token to present: the runner has
already authenticated the turn (`TurnRunner.authenticate`), so the call carries the verified claims in a context
variable that only this module sets, and the credential dependency (`agent_kit.http`) reads. A request that
arrives over the network runs in its own task, which never has them set, so a client cannot supply them.

This module imports nothing heavy, so the tool surface and the HTTP layer can share it.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from agent_kit.port import TurnClaims

_claims: ContextVar[TurnClaims | None] = ContextVar("agent_kit_turn_claims", default=None)


@contextmanager
def acting_under(claims: TurnClaims) -> Iterator[None]:
    """Within the block, requests this task makes to the app are made under `claims`."""
    token = _claims.set(claims)
    try:
        yield
    finally:
        _claims.reset(token)


def current_claims() -> TurnClaims | None:
    return _claims.get()
