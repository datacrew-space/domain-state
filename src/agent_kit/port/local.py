"""The local default credential: HMAC-signed, short-lived, one user, one run, one aggregate.

Token format `ak1.<base64url claims json>.<base64url HMAC-SHA256>`. The key is supplied by the host and held as
a `SecretStr`; it is never logged or put in an error. Other minters (a platform's delegated token) are plugins.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
from datetime import timedelta

from pydantic import SecretStr, ValidationError

from agent_kit.port.credentials import (
    AggregateRef,
    CredentialRefusedError,
    RefusalReason,
    TurnClaims,
    TurnCredential,
)
from domain_state.ports import Clock
from domain_state.types import Principal

_log = logging.getLogger(__name__)

PREFIX = "ak1"
MIN_KEY_LENGTH = 32


class WeakKeyError(ValueError):
    """The signing key is too short to be a key."""


def _b64(data: bytes) -> bytes:
    return base64.urlsafe_b64encode(data).rstrip(b"=")


def _unb64(data: bytes) -> bytes:
    return base64.urlsafe_b64decode(data + b"=" * (-len(data) % 4))


class HmacTurnCredentials:
    """`TurnCredentials` over stdlib HMAC. `agent_id` and `agent_role` fix who the agent acts as."""

    def __init__(self, key: SecretStr, clock: Clock, *, agent_id: str, agent_role: str) -> None:
        if len(key.get_secret_value()) < MIN_KEY_LENGTH:
            raise WeakKeyError(f"the signing key must be at least {MIN_KEY_LENGTH} characters")
        self._key = key
        self._clock = clock
        self.agent_id = agent_id
        self.agent_role = agent_role

    def _sign(self, payload: bytes) -> bytes:
        return _b64(hmac.new(self._key.get_secret_value().encode(), payload, hashlib.sha256).digest())

    async def mint(self, principal: Principal, aggregate: AggregateRef, run_id: str, ttl: timedelta) -> TurnCredential:
        now = self._clock.now()
        claims = TurnClaims(
            user_id=principal.actor_id,
            agent_id=self.agent_id,
            role=self.agent_role,
            run_id=run_id,
            aggregate_type=aggregate.type,
            aggregate_id=aggregate.id,
            issued_at=now,
            expires_at=now + ttl,
        )
        payload = _b64(claims.model_dump_json().encode())
        signed = PREFIX.encode() + b"." + payload
        token = (signed + b"." + self._sign(signed)).decode("ascii")
        return TurnCredential(token=SecretStr(token), claims=claims)

    async def verify(
        self, credential: str | SecretStr | None, *, aggregate: AggregateRef, run_id: str | None = None
    ) -> TurnClaims:
        try:
            claims = self._verify(credential)
            claims.require(aggregate.type, aggregate.id, run_id)
            return claims
        except CredentialRefusedError as refusal:
            _log.warning("turn credential refused: %s", refusal.reason.value)
            raise

    def _verify(self, credential: str | SecretStr | None) -> TurnClaims:
        if isinstance(credential, SecretStr):
            credential = credential.get_secret_value()
        if not credential:
            raise CredentialRefusedError(RefusalReason.missing)
        try:
            raw = credential.encode("utf-8")
        except UnicodeEncodeError:  # a lone surrogate: not a token anyone minted
            raise CredentialRefusedError(RefusalReason.malformed) from None
        parts = raw.split(b".")
        if len(parts) != 3 or parts[0] != PREFIX.encode():
            raise CredentialRefusedError(RefusalReason.malformed)
        prefix, payload, signature = parts
        if not hmac.compare_digest(self._sign(prefix + b"." + payload), signature):
            raise CredentialRefusedError(RefusalReason.bad_signature)
        try:
            claims = TurnClaims.model_validate_json(_unb64(payload))
        except (ValueError, ValidationError):  # binascii.Error and UnicodeError are ValueErrors
            raise CredentialRefusedError(RefusalReason.malformed) from None
        if claims.expires_at <= self._clock.now():
            raise CredentialRefusedError(RefusalReason.expired)
        return claims
