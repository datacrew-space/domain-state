"""A fake mdrag for the delegated-token tests: the exchange route and `GET /api/v1/users/me`, over an
`httpx.MockTransport`. No network, no live service.

It mints a fresh `dcd_` per exchange, remembers whose it is, and answers `users/me` as mdrag does: the owner's record
for a known token and the zeroed (anonymous) record, with a 200, for anything else.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass

import httpx

BASE_URL = "https://mdrag.example.test"
APP_CREDENTIAL = "app-" + uuid.uuid4().hex
EXPIRES_IN = 600
ANONYMOUS_SUBJECT = "dc_anonymous"


@dataclass
class Minted:
    user_id: str
    agent_run_id: str
    refresh_closed: bool = False
    expired: bool = False


class FakeMdrag:
    def __init__(self) -> None:
        self.users = {"dc_user-a": "user-a", "dc_user-b": "user-b"}
        self.tokens: dict[str, Minted] = {}
        self.requests: list[httpx.Request] = []
        self.down = False

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self)

    def expire(self, token: str) -> None:
        """mdrag now refuses `token` as expired, whatever the caller's clock says."""
        self.tokens[token].expired = True

    def close_refresh_window(self, token: str) -> None:
        self.tokens[token].refresh_closed = True

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.down:
            raise httpx.ConnectError("mdrag is down")
        if request.method == "POST" and request.url.path == "/api/v1/apps/token":
            return self._exchange(request)
        if request.method == "GET" and request.url.path == "/api/v1/users/me":
            return self._me(request)
        return httpx.Response(404, json={"error_code": "not_found"})

    def _exchange(self, request: httpx.Request) -> httpx.Response:
        if request.headers.get("X-DC-App-Credential") != APP_CREDENTIAL:
            return _refusal(401, "app_credential_invalid")
        body = json.loads(request.content)
        subject = body["subject_token"]
        if subject.startswith("dcd_"):
            held = self.tokens.get(subject)
            if held is None:
                return _refusal(401, "delegated_token_invalid")
            if held.refresh_closed:
                return _refusal(401, "delegated_token_refresh_expired")
            user_id = held.user_id
        elif subject == ANONYMOUS_SUBJECT:
            user_id = ""
        elif subject in self.users:
            user_id = self.users[subject]
        else:
            return _refusal(401, "subject_token_invalid")
        token = "dcd_" + uuid.uuid4().hex
        self.tokens[token] = Minted(user_id=user_id, agent_run_id=body["agent_run_id"])
        return httpx.Response(200, json={"access_token": token, "token_type": "Bearer", "expires_in": EXPIRES_IN})

    def _me(self, request: httpx.Request) -> httpx.Response:
        bearer = request.headers.get("authorization", "").removeprefix("Bearer ")
        held = self.tokens.get(bearer)
        if held is None:
            return httpx.Response(200, json={"user_id": "", "email": ""})
        if held.expired:
            return _refusal(401, "delegated_token_expired")
        return httpx.Response(
            200,
            json={
                "user_id": held.user_id,
                "email": f"{held.user_id}@example.test" if held.user_id else "",
                "app_slug": "app",
                "actor": "agent-kit",
                "agent_run_id": held.agent_run_id,
            },
        )


def _refusal(status: int, code: str) -> httpx.Response:
    return httpx.Response(status, json={"detail": "refused", "error_code": code})
