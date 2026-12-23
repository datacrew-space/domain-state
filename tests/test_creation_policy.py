"""An app's `CreationPolicy`: the person a record is for owns it, the actor stays whoever made the call, and what the
server writes at birth goes in the creating commit."""

from __future__ import annotations

import asyncio
import uuid

import pytest

from domain_state.definition import Domain
from domain_state.errors import (
    FieldNotWritableError,
    GuardFailedError,
    IdempotencyMismatchError,
    ValidationFailedError,
)
from domain_state.frames import FRAME_LIST
from domain_state.ops import OpContext
from domain_state.ports import AllowAllAuthorizer, Creation, CreationPolicyError, UlidFactory
from domain_state.service import DomainService
from domain_state.types import ActorKind, Principal
from tests import grant_domain
from tests.conftest import AGENT, EDITOR, OWNER, FakeClock

PERSON = OWNER
OTHER = EDITOR


def ctx(principal: Principal = AGENT, **kwargs) -> OpContext:
    kwargs.setdefault("op_id", uuid.uuid4().hex)
    return OpContext(principal=principal, **kwargs)


def grant(actor_id: str, role: str = "editor", **more) -> dict:
    return {"actor_id": actor_id, "role": role, **more}


class ForPerson:
    """What an app's policy does: an agent creates for a person it proved; the agent gets an editor grant."""

    def __init__(self, person: str = PERSON.actor_id, items=None, error: Exception | None = None) -> None:
        self.person, self.items, self.error = person, items, error
        self.calls: list[tuple[str, str, str | None]] = []

    async def for_create(self, principal, type_name, scope_id):
        self.calls.append((principal.actor_id, type_name, scope_id))
        await asyncio.sleep(0)
        if self.error is not None:
            raise self.error
        if principal.actor_kind is not ActorKind.agent:
            return None
        items = self.items if self.items is not None else {"grants": [grant(principal.actor_id)]}
        return Creation(owner_id=self.person, items=items)


class RecordingIds(UlidFactory):
    def __init__(self) -> None:
        self.minted: list[str] = []

    def new_id(self) -> str:
        self.minted.append(super().new_id())
        return self.minted[-1]


def service_for(store, policy, **kwargs) -> DomainService:
    return DomainService(
        grant_domain.domain, store, AllowAllAuthorizer(), clock=FakeClock(), creation_policy=policy, **kwargs
    )


async def listed(service: DomainService, principal: Principal) -> list[str]:
    return [row.id for row in (await service.list_own("session", principal)).items]


async def nothing_written(service: DomainService, ids: RecordingIds) -> None:
    for minted in ids.minted:
        assert await service.store.load(minted) is None
        assert await service.store.history(minted) == []
    for principal in (PERSON, OTHER, AGENT):
        assert await listed(service, principal) == []


async def test_what_an_agent_creates_for_a_person_is_in_that_persons_list_and_no_one_elses(every_store):
    policy = ForPerson()
    service = service_for(every_store, policy)
    made = await service.create("session", {"title": "t"}, ctx(), scope_id="s1")
    assert await listed(service, PERSON) == [made.aggregate_id]
    assert await listed(service, OTHER) == []
    assert await listed(service, AGENT) == []
    assert policy.calls == [(AGENT.actor_id, "session", "s1")]


async def test_the_server_item_is_in_version_one_and_every_frame_names_the_agent(every_store):
    service = service_for(every_store, ForPerson())
    request = ctx()
    made = await service.create("session", {"title": "t"}, request)
    read = await service.get("session", made.aggregate_id, PERSON)
    assert made.version == read.version == 1
    (item,) = read.aggregate["grants"]
    assert (item["actor_id"], item["role"]) == (AGENT.actor_id, "editor")
    assert [c.item for c in made.changed if c.collection == "grants"] == [item]
    frames = await service.history("session", made.aggregate_id, PERSON)
    assert [(f.type, f.version, f.seq) for f in frames] == [("aggregate_created", 1, 0), ("item_created", 1, 1)]
    for frame in FRAME_LIST.validate_python(frames):
        assert (frame.actor.actor_id, frame.actor.actor_kind) == (AGENT.actor_id, ActorKind.agent)
        assert frame.ai_assisted
    assert request.server_item_ids == frozenset()


@pytest.mark.parametrize(
    ("data", "error"),
    [
        ({"title": "t", "owner_id": "u-editor"}, ValidationFailedError),
        ({"title": "t", "grants": [grant("u-editor")]}, FieldNotWritableError),
    ],
)
async def test_the_request_cannot_set_the_owner_or_the_items(every_store, data, error):
    ids = RecordingIds()
    service = service_for(every_store, ForPerson(), ids=ids)
    with pytest.raises(error):
        await service.create("session", data, ctx())
    await nothing_written(service, ids)


async def test_aggregate_guards_and_item_hooks_see_which_items_are_the_servers(store):
    seen: dict[str, frozenset[str]] = {}

    class Seen:
        name, applies_to = "seen", "grants"

        async def on_write(self, ctx, before, after):
            seen["hook"] = ctx.server_item_ids

    domain = Domain("seen", roles=["owner", "agent:author"])
    sessions = domain.aggregate(grant_domain.Session, name="session")
    sessions.item_hook(Seen())
    sessions.guard("seen", applies_to="aggregate")(
        lambda ctx, before, after: seen.__setitem__("guard", ctx.server_item_ids)
    )
    service = DomainService(domain, store, AllowAllAuthorizer(), creation_policy=ForPerson())
    made = await service.create("session", {"title": "t"}, ctx())
    (item,) = (await service.get("session", made.aggregate_id, PERSON)).aggregate["grants"]
    assert seen == {"hook": frozenset({item["id"]}), "guard": frozenset({item["id"]})}


async def test_the_server_item_mark_is_no_part_of_the_request_envelope():
    with pytest.raises(ValueError, match="server_item_ids"):
        OpContext(principal=AGENT, op_id="o", server_item_ids=frozenset({"x"}))


async def test_a_callers_own_item_in_that_collection_is_held_to_the_normal_rules(every_store):
    service = service_for(every_store, ForPerson())
    made = await service.create("session", {"title": "t"}, ctx())
    with pytest.raises(FieldNotWritableError):
        await service.create_item("session", made.aggregate_id, "grants", grant("agent-two"), ctx())
    with pytest.raises(GuardFailedError, match="never gives"):
        await service.create_item("session", made.aggregate_id, "grants", {}, ctx())
    (item,) = (await service.get("session", made.aggregate_id, PERSON)).aggregate["grants"]
    with pytest.raises(FieldNotWritableError):
        await service.update_item(
            "session", made.aggregate_id, "grants", item["id"], {"role": "viewer"}, ctx(base_version=made.version)
        )


@pytest.mark.parametrize(
    ("items", "error"),
    [
        ({"grants": [grant(AGENT.actor_id, role="boss")]}, ValidationFailedError),
        ({"grants": [grant(AGENT.actor_id, unknown=1)]}, ValidationFailedError),
        ({"grants": [grant("")]}, GuardFailedError),
        ({"grants": [grant("a"), grant("a")]}, GuardFailedError),
        ({"nothing": [{}]}, CreationPolicyError),
        ({"grants": [grant("a", id="chosen")]}, CreationPolicyError),
        ({"grants": [grant("a", position="a0")]}, CreationPolicyError),
        ({"grants": [grant("a", parent_id="x")]}, CreationPolicyError),
        ({"grants": [grant("a", verdict="dismissed")]}, CreationPolicyError),
        ({"grants": [grant("a", schema_version=9)]}, CreationPolicyError),
    ],
)
async def test_server_items_are_still_validated_and_a_bad_one_writes_nothing(every_store, items, error):
    ids = RecordingIds()
    service = service_for(every_store, ForPerson(items=items), ids=ids)
    with pytest.raises(error):
        await service.create("session", {"title": "t"}, ctx())
    await nothing_written(service, ids)


async def test_a_policy_that_raises_writes_nothing_and_leaves_the_op_id_free(every_store):
    ids = RecordingIds()
    policy = ForPerson(error=FieldNotWritableError("start this with the person's token"))
    service = service_for(every_store, policy, ids=ids)
    request = ctx()
    with pytest.raises(FieldNotWritableError, match="person's token"):
        await service.create("session", {"title": "t"}, request)
    await nothing_written(service, ids)
    policy.error = None
    made = await service.create("session", {"title": "t"}, request)
    assert await listed(service, PERSON) == [made.aggregate_id]


async def test_a_replay_returns_the_first_result_without_asking_the_policy_again(every_store):
    policy = ForPerson()
    service = service_for(every_store, policy)
    request = ctx()
    first = await service.create("session", {"title": "t"}, request)
    policy.person = OTHER.actor_id
    policy.error = FieldNotWritableError("the token is gone")
    assert await service.create("session", {"title": "t"}, request) == first
    assert len(policy.calls) == 1
    with pytest.raises(IdempotencyMismatchError):
        await service.create("session", {"title": "other"}, request)
    assert await listed(service, PERSON) == [first.aggregate_id]
    assert await listed(service, OTHER) == []
    assert len((await service.get("session", first.aggregate_id, PERSON)).aggregate["grants"]) == 1


async def test_two_racing_creates_with_one_op_id_make_one_record_with_one_item(every_store):
    service = service_for(every_store, ForPerson())
    request = ctx()
    first, second = await asyncio.gather(
        service.create("session", {"title": "t"}, request), service.create("session", {"title": "t"}, request)
    )
    assert first == second
    assert await listed(service, PERSON) == [first.aggregate_id]
    assert len((await service.get("session", first.aggregate_id, PERSON)).aggregate["grants"]) == 1


async def test_a_dry_run_checks_the_policy_and_writes_nothing(every_store):
    ids = RecordingIds()
    service = service_for(every_store, ForPerson(), ids=ids)
    result = await service.create("session", {"title": "t"}, ctx(dry_run=True))
    assert result.dry_run and [c.collection for c in result.changed] == [None, "grants"]
    await nothing_written(service, ids)
    refusing = service_for(every_store, ForPerson(items={"grants": [grant("")]}))
    with pytest.raises(GuardFailedError):
        await refusing.create("session", {"title": "t"}, ctx(dry_run=True))


async def test_import_does_not_consult_the_policy(every_store):
    policy = ForPerson()
    service = service_for(every_store, policy)
    data = {"id": "imported-1", "title": "t", "grants": [], "turns": []}
    await service.import_aggregate("session", data, ctx(PERSON))
    assert policy.calls == []
    assert await listed(service, PERSON) == ["imported-1"]
    assert (await service.get("session", "imported-1", PERSON)).aggregate["grants"] == []


@pytest.mark.parametrize("policy", [None, ForPerson()], ids=["no-policy", "policy-says-default"])
async def test_without_a_decision_the_creator_owns_and_an_agents_record_is_nobodys(every_store, policy):
    service = service_for(every_store, policy)
    by_person = await service.create("session", {"title": "p"}, ctx(PERSON))
    assert await listed(service, PERSON) == [by_person.aggregate_id]
    assert (await service.get("session", by_person.aggregate_id, PERSON)).aggregate["grants"] == []
    if policy is None:
        by_agent = await service.create("session", {"title": "a"}, ctx(AGENT))
        assert await listed(service, AGENT) == []
        assert await listed(service, PERSON) == [by_person.aggregate_id]
        assert (await service.get("session", by_agent.aggregate_id, PERSON)).aggregate["grants"] == []


async def test_a_backfill_leaves_an_agents_earlier_record_unlisted(every_store):
    earlier = await service_for(every_store, None).create("session", {"title": "old"}, ctx(AGENT))
    service = service_for(every_store, ForPerson())
    later = await service.create("session", {"title": "new"}, ctx(AGENT))
    report = await service.backfill_listing()
    assert (report.updated, report.skipped, report.skipped_sample) == (0, 1, [earlier.aggregate_id])
    assert await listed(service, PERSON) == [later.aggregate_id]
    assert await listed(service, AGENT) == []
