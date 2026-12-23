"""A test domain for `CreationPolicy`: a listable `session` whose `grants` are closed to agents, by field class and by
guards, so that only the server's own write can give a creating agent its grant."""

from __future__ import annotations

from typing import Literal

from pydantic import Field

from domain_state.definition import Domain
from domain_state.errors import GuardFailedError
from domain_state.fields import guarded
from domain_state.model import Aggregate, Item
from domain_state.types import ActorKind

domain = Domain("grant", roles=["owner", "editor", "agent:author", "viewer"])


class Grant(Item):
    title_field = None

    actor_id: str = guarded("", roles=["owner"])
    role: Literal["editor", "viewer"] = guarded("viewer", roles=["owner"])


class Turn(Item):
    title: str


class Session(Aggregate):
    title: str
    grants: list[Grant] = Field(default_factory=list)
    turns: list[Turn] = Field(default_factory=list)


sessions = domain.aggregate(Session, name="session", path="sessions")
sessions.listable()


@sessions.guard("agents_give_no_access", applies_to="grants")
def agents_give_no_access(ctx, before, after):
    if ctx.principal.actor_kind is not ActorKind.agent:
        return
    if after is not None and after.id in ctx.server_item_ids:
        return
    raise GuardFailedError("an agent never gives or changes access")


@sessions.guard("a_grant_names_someone", applies_to="grants")
def a_grant_names_someone(ctx, before, after):
    if after is not None and not after.actor_id:
        raise GuardFailedError("a grant names an actor")


@sessions.guard("one_grant_per_actor", applies_to="aggregate")
def one_grant_per_actor(ctx, before, after):
    actors = [g.actor_id for g in after.grants]
    if len(actors) != len(set(actors)):
        raise GuardFailedError("one grant per actor")
