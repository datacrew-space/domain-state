"""The per-turn credential port (contract section 3)."""

from __future__ import annotations

from datetime import datetime, timedelta
from enum import StrEnum
from typing import Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, SecretStr

from domain_state.types import ActorKind, Principal


class AggregateRef(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    type: str
    id: str


class RefusalReason(StrEnum):
    """Why a credential was refused. For server logs only: callers are told nothing but "refused"."""

    missing = "missing"
    malformed = "malformed"
    bad_signature = "bad_signature"
    expired = "expired"
    wrong_aggregate = "wrong_aggregate"
    wrong_run = "wrong_run"
    run_ended = "run_ended"
    """The run the credential belongs to is not running any more. Raised by the turn module, not by a signer."""


class CredentialRefusedError(Exception):
    def __init__(self, reason: RefusalReason) -> None:
        super().__init__(f"credential refused: {reason.value}")
        self.reason = reason


class TurnClaims(BaseModel):
    """What a verified credential says. One user, one run, one aggregate."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    user_id: str
    """The delegating person's `actor_id`."""
    agent_id: str
    """The `actor_id` the agent acts as."""
    role: str
    run_id: str
    aggregate_type: str
    aggregate_id: str
    issued_at: datetime
    expires_at: datetime

    def principal(self) -> Principal:
        """The principal a host's auth returns for this credential; `agent_run_id` attributes every write (R21)."""
        return Principal(
            actor_id=self.agent_id,
            actor_kind=ActorKind.agent,
            role=self.role,
            ai_assisted=True,
            agent_run_id=self.run_id,
        )

    def require(self, aggregate_type: str, aggregate_id: str, run_id: str | None = None) -> None:
        """Refuse a credential used on another aggregate, or (when `run_id` is given) for another run."""
        if (self.aggregate_type, self.aggregate_id) != (aggregate_type, aggregate_id):
            raise CredentialRefusedError(RefusalReason.wrong_aggregate)
        if run_id is not None and run_id != self.run_id:
            raise CredentialRefusedError(RefusalReason.wrong_run)


class TurnCredential(BaseModel):
    """A minted credential. `token` is a secret: it is never logged, and `repr` hides it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    token: SecretStr
    claims: TurnClaims


@runtime_checkable
class TurnCredentials(Protocol):
    async def mint(self, principal: Principal, aggregate: AggregateRef, run_id: str, ttl: timedelta) -> TurnCredential:
        """A credential for `principal`'s agent turn `run_id` on `aggregate`, valid for `ttl`."""
        ...

    async def verify(
        self, credential: str | SecretStr | None, *, aggregate: AggregateRef, run_id: str | None = None
    ) -> TurnClaims:
        """The claims, or `CredentialRefusedError` with a named reason. Verification is bound to scope: a
        credential for another aggregate (or, when `run_id` is given, another run) is refused here, so no caller
        has a check to forget. This checks authenticity, expiry and scope only; whether the run is still running
        is the turn module's check (`TurnRunner.authenticate`)."""
        ...
