"""The turn tests' world: a service over the memory or SQLite store, a renewable lock, credentials and a room."""

from __future__ import annotations

from dataclasses import dataclass

from pydantic import SecretStr

from agent_kit.port import HmacTurnCredentials
from agent_kit.turns import RenewableInMemoryTurnLock, TurnConfig, TurnRunner
from domain_state.ports import AllowAllAuthorizer, Authorizer
from domain_state.service import DomainService
from domain_state.stores.memory import InMemoryStore
from domain_state.stores.sqlite import SqliteStore
from tests.agent_kit.turn_domain import SYSTEM, NotesSurface, domain
from tests.conftest import FakeClock, ctx

KEY = SecretStr("t" * 40)


@dataclass
class World:
    service: DomainService
    lock: RenewableInMemoryTurnLock
    clock: FakeClock
    credentials: HmacTurnCredentials
    surface: NotesSurface
    room: str
    store: InMemoryStore | SqliteStore

    def runner(self, agent, **config) -> TurnRunner:
        return TurnRunner(
            self.service,
            agent=agent,
            credentials=self.credentials,
            tools=self.surface,
            system_principal=SYSTEM,
            config=TurnConfig(**config),
        )

    def fresh_process(self) -> World:
        """A second process: its own service, credentials and surface over the same store and the same lock."""
        service = DomainService(domain, self.store, AllowAllAuthorizer(), clock=self.clock, turn_lock=self.lock)
        credentials = HmacTurnCredentials(KEY, self.clock, agent_id="agent-kit", agent_role="agent:author")
        return World(service, self.lock, self.clock, credentials, NotesSurface(service), self.room, self.store)

    async def runs(self) -> list[dict]:
        return (await self.service.get("room", self.room, SYSTEM)).aggregate["runs"]

    async def state(self) -> dict:
        return (await self.service.get("room", self.room, SYSTEM)).aggregate

    async def another_room(self, title: str = "Other") -> str:
        return (await self.service.create("room", {"title": title}, ctx())).aggregate_id


async def build_world(kind: str, clock: FakeClock, authorizer: Authorizer | None = None) -> World:
    store = InMemoryStore() if kind == "memory" else SqliteStore(":memory:")
    lock = RenewableInMemoryTurnLock()
    service = DomainService(domain, store, authorizer or AllowAllAuthorizer(), clock=clock, turn_lock=lock)
    credentials = HmacTurnCredentials(KEY, clock, agent_id="agent-kit", agent_role="agent:author")
    room = (await service.create("room", {"title": "Planning"}, ctx())).aggregate_id
    return World(service, lock, clock, credentials, NotesSurface(service), room, store)


def make(runners: list[TurnRunner], world: World, agent, **config) -> TurnRunner:
    runner = world.runner(agent, **config)
    runners.append(runner)
    return runner
