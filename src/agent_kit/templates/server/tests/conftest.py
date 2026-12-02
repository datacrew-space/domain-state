"""Fixtures: the real app wired over an in-memory store, with the local issuer's tokens."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Any

import httpx
import pytest
from agent_kit.plugins import load_agent
from fastapi import FastAPI

from app.identity_local import LocalIdentity, LocalIssuer
from app.main import build_app, open_store
from app.settings import Settings

SCOPE = "person-a@example.test"
OTHER_SCOPE = "person-b@example.test"


@dataclass
class Running:
    app: FastAPI
    issuer: LocalIssuer
    client: httpx.AsyncClient

    def headers(self, subject: str = "person-a", scope: str = SCOPE, *, agent: bool = False) -> dict[str, str]:
        token = self.issuer.mint(subject=subject, scope=scope, agent=agent)
        return {"Authorization": f"Bearer {token}"}

    async def create_record(self, headers: dict[str, str], scope: str = SCOPE, title: str = "A record") -> str:
        response = await self.client.post(
            "/records", headers=headers, json={"op_id": uuid.uuid4().hex, "scope_id": scope, "data": {"title": title}}
        )
        assert response.status_code in (200, 201), response.text
        return response.json()["aggregate_id"]


def make_app(agent: dict[str, Any] | None = None, **settings: Any) -> tuple[FastAPI, LocalIssuer]:
    """The app as a deployment builds it: settings in, agent plugin loaded by name, identity provider supplied."""
    config = Settings(database=":memory:", agent=agent or {"plugin": "echo"}, **settings)
    identity = LocalIdentity(LocalIssuer())
    app = build_app(config, identity=identity, agent=load_agent(config.agent), store=open_store(config.database))
    return app, identity.issuer


@pytest.fixture
async def running() -> AsyncIterator[Running]:
    app, issuer = make_app()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://app.test") as client:
        yield Running(app, issuer, client)


@pytest.fixture
def new_app() -> Callable[..., tuple[FastAPI, LocalIssuer]]:
    return make_app
