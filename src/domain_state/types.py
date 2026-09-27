"""Shared value types: who is acting, the closed error-code registry, concurrency classes, ids.

The `Principal` is built by the host app from its credential (design D6); nothing in a request
body can set any of its fields, which is what keeps attribution truthful (spec R21).
"""

from __future__ import annotations

import os
import time
from datetime import UTC, datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict


class ActorKind(StrEnum):
    """Kinds of actor the spec distinguishes (R22)."""

    human = "human"
    agent = "agent"
    reader = "reader"
    link = "link"
    system = "system"


class Principal(BaseModel):
    """The acting identity for one request. `actor_id` must be a stable principal id, not an email (R21)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    actor_id: str
    actor_kind: ActorKind
    role: str
    ai_assisted: bool = False
    agent_run_id: str | None = None

    def ref(self) -> ActorRef:
        return ActorRef(
            actor_id=self.actor_id, actor_kind=self.actor_kind, role=self.role, agent_run_id=self.agent_run_id
        )


class ActorRef(BaseModel):
    """What a frame records about its actor; copied from the Principal, never from the request."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    actor_id: str
    actor_kind: ActorKind
    role: str
    agent_run_id: str | None = None


class ErrorCode(StrEnum):
    """The closed error registry (R25). Adding a code is a spec change."""

    validation_failed = "validation_failed"
    field_not_writable = "field_not_writable"
    version_required = "version_required"
    version_conflict = "version_conflict"
    not_found = "not_found"
    transition_not_allowed = "transition_not_allowed"
    idempotency_mismatch = "idempotency_mismatch"
    turn_in_progress = "turn_in_progress"
    dependency_unavailable = "dependency_unavailable"
    guard_failed = "guard_failed"
    ref_broken = "ref_broken"


class Concurrency(StrEnum):
    """R15: `strict` ops need a matching base_version; `commutative` ops cannot overwrite others' content."""

    strict = "strict"
    commutative = "commutative"


_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


def new_ulid(now_ms: int | None = None) -> str:
    """26-char time-sortable id (48-bit ms timestamp + 80 random bits, Crockford base32), design D4."""
    ms = int(time.time() * 1000) if now_ms is None else now_ms
    value = (ms << 80) | int.from_bytes(os.urandom(10), "big")
    chars = []
    for _ in range(26):
        chars.append(_CROCKFORD[value & 31])
        value >>= 5
    return "".join(reversed(chars))


def utcnow() -> datetime:
    return datetime.now(UTC)
