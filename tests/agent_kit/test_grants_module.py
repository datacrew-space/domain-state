"""The grants module on its own: it imports nothing from an app, a grant never reaches further than the owner does,
and the items it has the server write are ones the aggregate takes."""

from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest

from agent_kit import grants
from agent_kit.grants import Access, Grant, GrantAuthorizer, GrantCreationPolicy, GrantPrincipal
from domain_state.model import ITEM_SYSTEM_FIELDS
from domain_state.ports import AggregateMeta
from domain_state.types import ActorKind

LIBRARY = {"agent_kit", "domain_state", "fastapi", "pydantic", "starlette"}


def test_the_module_imports_nothing_from_an_app():
    tree = ast.parse(Path(grants.__file__).read_text(encoding="utf-8"))
    imported = [node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)]
    imported += [alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names]
    assert not [name for name in imported if name.split(".")[0] not in LIBRARY | sys.stdlib_module_names], imported
    assert not [node for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.level]


def principal(kind: ActorKind, actor: str = "agent-one", scope: str = "person-a", **more) -> GrantPrincipal:
    role = "agent:caller" if kind is ActorKind.agent else "owner"
    return GrantPrincipal(actor_id=actor, actor_kind=kind, role=role, scope=scope, **more)


def authorizer(*, ceiling: Access = Access.write, scope_admits_agents: bool = False) -> GrantAuthorizer:
    async def held(meta: AggregateMeta) -> list[dict]:
        return [{"id": "g1", "kind": "agent", "grantee_id": "agent-one", "role": "editor", "verdict": "kept"}]

    async def cap(meta: AggregateMeta) -> Access:
        return ceiling

    return GrantAuthorizer(
        grants_of=held, ceiling=cap, scope_admits_agents=scope_admits_agents, read_only_roles=["viewer"]
    )


RECORD = AggregateMeta(type="thing", id="t1", scope_id="person-a")


@pytest.mark.parametrize(
    ("ceiling", "read", "write"),
    [(Access.write, True, True), (Access.read, True, False), (Access.none, False, False)],
)
async def test_a_grant_never_reaches_further_than_the_ceiling(ceiling, read, write):
    rule = authorizer(ceiling=ceiling)
    agent = principal(ActorKind.agent)
    assert await rule.can_read(agent, RECORD) is read
    assert await rule.can_write(agent, RECORD) is write


async def test_whether_a_matching_scope_admits_an_agent_is_the_apps_choice():
    stranger = principal(ActorKind.agent, "agent-two")
    assert not await authorizer().can_read(stranger, RECORD)
    assert await authorizer(scope_admits_agents=True).can_read(stranger, RECORD)


async def test_an_agent_creates_only_in_the_owners_scope_or_its_own():
    rule = authorizer()
    for scope, person, allowed in (
        ("agent-one", None, True),
        ("person-a", None, False),
        ("person-a", "person-a", True),
        ("agent-one", "person-a", False),
    ):
        meta = AggregateMeta(type="thing", id=None, scope_id=scope)
        assert await rule.can_write(principal(ActorKind.agent, person_id=person), meta) is allowed, (scope, person)


async def test_the_creating_items_are_fields_of_a_grant_that_the_engine_does_not_set():
    creation = await GrantCreationPolicy().for_create(
        principal(ActorKind.agent, person_id="person-a"), "thing", "person-a"
    )
    assert creation is not None and creation.owner_id == "person-a"
    (item,) = creation.items[grants.COLLECTION]
    assert set(item) <= set(Grant.model_fields)
    assert not set(item) & set(ITEM_SYSTEM_FIELDS)
    assert item == {"kind": "agent", "grantee_id": "agent-one", "role": "editor"}


async def test_a_person_and_a_running_turn_get_no_creating_items():
    policy = GrantCreationPolicy()
    assert await policy.for_create(principal(ActorKind.human), "thing", "person-a") is None
    assert await policy.for_create(principal(ActorKind.agent, agent_run_id="r1"), "thing", "person-a") is None
