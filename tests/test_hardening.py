"""Regression tests for the adversarial review's findings (design: "Security/correctness fix decisions").

Each section names its finding number. Tests go through `DomainService`, over both store adapters where the
bug lived in the storage seam.
"""

from __future__ import annotations

import asyncio

import pytest
from pydantic import BaseModel, Field

from domain_state.citations import FakeSourceResolver
from domain_state.definition import Domain
from domain_state.errors import (
    FieldNotWritableError,
    NotFoundError,
    RefBrokenError,
    TransitionNotAllowedError,
    ValidationFailedError,
    VersionConflictError,
)
from domain_state.fields import derived, guarded, immutable, open_field
from domain_state.frames import reduce_frames
from domain_state.model import Aggregate, Item, Lifecycle, Transition
from domain_state.ops import OpContext
from domain_state.ports import AllowAllAuthorizer
from domain_state.service import DomainService
from domain_state.stores.memory import InMemoryStore
from domain_state.stores.sqlite import SqliteStore
from domain_state.types import ActorKind, Principal
from examples import estimate_domain
from tests.conftest import AGENT, OWNER, FakeClock, ctx
from tests.mongo_support import MONGO, mongo_store
from tests.postgres_support import POSTGRES, postgres_store


@pytest.fixture(params=["memory", "sqlite", POSTGRES, MONGO])
async def any_store(request, tmp_path):
    if request.param == "postgres":
        async with postgres_store() as pg:
            yield pg
    elif request.param == "mongo":
        async with mongo_store() as mongo:
            yield mongo
    elif request.param == "memory":
        yield InMemoryStore()
    else:
        yield SqliteStore(str(tmp_path / "state.db"))


def _estimates(store) -> DomainService:
    return DomainService(estimate_domain.domain, store, AllowAllAuthorizer(), clock=FakeClock())


# --- 1 / 11: one op_id, two racing creates or imports -> one aggregate, the loser replays --------------------


async def test_racing_creates_with_one_op_id_converge_on_one_aggregate(any_store):
    service = _estimates(any_store)
    same = OpContext(principal=OWNER, op_id="tool-call-1")
    racer: dict = {}

    async def retry_lands_first() -> None:
        racer["result"] = await service.create("estimate", {"title": "K"}, same)

    any_store.run_before_next_commit(retry_lands_first)
    first = await service.create("estimate", {"title": "K"}, same)
    assert first.aggregate_id == racer["result"].aggregate_id
    assert first == racer["result"]


async def test_concurrent_creates_with_one_op_id_converge_on_one_aggregate(any_store):
    service = _estimates(any_store)
    same = OpContext(principal=OWNER, op_id="tool-call-2")
    results = await asyncio.gather(*[service.create("estimate", {"title": "K"}, same) for _ in range(4)])
    assert len({r.aggregate_id for r in results}) == 1


async def test_racing_imports_with_one_op_id_replay_instead_of_conflicting(any_store):
    service = _estimates(any_store)
    same = OpContext(principal=OWNER, op_id="import-1")
    doc = {"id": "legacy-1", "title": "Legacy"}
    racer: dict = {}

    async def retry_lands_first() -> None:
        racer["result"] = await service.import_aggregate("estimate", doc, same)

    any_store.run_before_next_commit(retry_lands_first)
    first = await service.import_aggregate("estimate", doc, same)
    assert first == racer["result"]
    assert len(await service.history("estimate", "legacy-1", OWNER)) == 1


# --- 10: create/import idempotency is scoped to (type, scope, principal), not global per type ---------------

ALICE = Principal(actor_id="alice", actor_kind=ActorKind.human, role="owner")
BOB = Principal(actor_id="bob", actor_kind=ActorKind.human, role="owner")


HOME_SCOPE = {"alice": "sa", "bob": "sb"}


class HomeScopes:
    """Each principal sees and writes only its home scope."""

    async def can_read(self, principal, meta):
        return meta.scope_id == HOME_SCOPE.get(principal.actor_id)

    async def can_write(self, principal, meta):
        return meta.scope_id == HOME_SCOPE.get(principal.actor_id)


def _scoped() -> DomainService:
    return DomainService(estimate_domain.domain, InMemoryStore(), HomeScopes(), clock=FakeClock())


async def test_two_principals_reusing_an_op_id_in_their_own_scopes_both_create(tmp_path):
    service = _scoped()
    a = await service.create("estimate", {"title": "A"}, OpContext(principal=ALICE, op_id="orch:step:1"), scope_id="sa")
    b = await service.create("estimate", {"title": "B"}, OpContext(principal=BOB, op_id="orch:step:1"), scope_id="sb")
    assert a.aggregate_id != b.aggregate_id
    assert (await service.get("estimate", b.aggregate_id, BOB)).aggregate["title"] == "B"
    again = await service.create(
        "estimate", {"title": "A"}, OpContext(principal=ALICE, op_id="orch:step:1"), scope_id="sa"
    )
    assert again == a


# --- 11: import is not a cross-scope existence oracle -------------------------------------------------------


async def test_importing_an_id_that_exists_in_another_scope_looks_like_a_scope_refusal():
    service = _scoped()
    alices = await service.create("estimate", {"title": "A"}, OpContext(principal=ALICE, op_id="a1"), scope_id="sa")
    with pytest.raises(NotFoundError) as taken:
        doc = {"id": alices.aggregate_id, "title": "squat"}
        await service.import_aggregate("estimate", doc, OpContext(principal=BOB, op_id="b1"), scope_id="sb")
    with pytest.raises(NotFoundError) as refused:
        doc = {"id": alices.aggregate_id, "title": "squat"}
        await service.import_aggregate("estimate", doc, OpContext(principal=BOB, op_id="b2"), scope_id="sa")
    assert taken.value.payload() == refused.value.payload()
    assert "current_version" not in taken.value.payload()


async def test_importing_an_id_the_caller_can_see_is_still_a_version_conflict():
    service = _scoped()
    doc = {"id": "legacy-a", "title": "A"}
    await service.import_aggregate("estimate", doc, OpContext(principal=ALICE, op_id="i1"), scope_id="sa")
    with pytest.raises(VersionConflictError) as err:
        await service.import_aggregate("estimate", doc, OpContext(principal=ALICE, op_id="i2"), scope_id="sa")
    assert err.value.current_version == 1


async def test_a_racing_import_of_the_same_id_under_another_op_id_gets_the_domain_error(any_store):
    service = _estimates(any_store)
    doc = {"id": "legacy-2", "title": "Legacy"}

    async def other_import_lands_first() -> None:
        await service.import_aggregate("estimate", doc, OpContext(principal=OWNER, op_id="other"))

    any_store.run_before_next_commit(other_import_lands_first)
    with pytest.raises(VersionConflictError) as err:
        await service.import_aggregate("estimate", doc, OpContext(principal=OWNER, op_id="mine"))
    assert err.value.current_version == 1 and "already exists" in err.value.message


# --- 7: an item verb sent without `collection` reports the item, not the root, in its 409 -------------------


async def test_item_verb_without_collection_reports_the_touched_item_in_its_conflict():
    service = _estimates(InMemoryStore())
    agg = (await service.create("estimate", {"title": "K"}, ctx())).aggregate_id
    created = await service.create_item("estimate", agg, "line_items", {"title": "tile"}, ctx())
    item_id, seen = created.changed[0].id, created.version
    await service.update_item("estimate", agg, "line_items", item_id, {"notes": "edited"}, ctx(base_version=seen))
    verb = {"op": "verb", "name": "mark_not_needed", "item_id": item_id, "args": {"reason": "x"}}
    with pytest.raises(VersionConflictError) as err:
        await service.apply("estimate", agg, [verb], ctx(AGENT, base_version=seen))
    assert err.value.touched_items_changed is True
    [current] = err.value.current_items
    assert (current["collection"], current["id"]) == ("line_items", item_id)
    assert current["item"]["notes"] == "edited"


# --- 3: a same-aggregate ref on the root is refused at registration ------------------------------------------


class _Phase(Item):
    title: str = "p"


def test_a_root_field_cannot_declare_a_same_aggregate_ref():
    class Plan(Aggregate):
        title: str
        lead_phase: str | None = open_field(None, ref="phases")
        phases: list[_Phase] = Field(default_factory=list)

    with pytest.raises(ValueError, match="lead_phase"):
        Domain("root_refs", roles=["owner"]).aggregate(Plan, name="plan")


# --- 4: field classes inside a value object are enforced like top-level ones ---------------------------------


class Terms(BaseModel):
    note: str = ""
    approved_by: str | None = guarded(None, roles=["owner"])
    signed_at: str | None = immutable(None)
    subtotal: float = derived(0.0)


class Deal(Item):
    title: str = "d"
    terms: Terms = open_field(default_factory=Terms)


class Book(Aggregate):
    title: str
    deals: list[Deal] = Field(default_factory=list)


_books = Domain("books", roles=["owner", "agent:author"])
_books.aggregate(Book, name="book")


async def _deal(service, **data):
    agg = (await service.create("book", {"title": "B"}, ctx())).aggregate_id
    created = await service.create_item("book", agg, "deals", data, ctx())
    return agg, created.changed[0].id, created.version


@pytest.mark.parametrize(
    ("nested", "field"),
    [
        ({"approved_by": "agent-emma"}, "terms.approved_by"),
        ({"signed_at": "forged"}, "terms.signed_at"),
        ({"subtotal": 9999}, "terms.subtotal"),
    ],
)
async def test_an_agent_cannot_write_a_non_open_field_inside_a_value_object(nested, field):
    service = DomainService(_books, InMemoryStore(), AllowAllAuthorizer())
    agg, deal, version = await _deal(service)
    with pytest.raises(FieldNotWritableError) as err:
        await service.update_item("book", agg, "deals", deal, {"terms": nested}, ctx(AGENT, base_version=version))
    assert err.value.field == field
    item = (await service.get_item("book", agg, "deals", deal, OWNER)).item
    assert item["terms"] == {"note": "", "approved_by": None, "signed_at": None, "subtotal": 0.0}


async def test_value_object_field_classes_hold_on_create_and_open_fields_stay_open():
    service = DomainService(_books, InMemoryStore(), AllowAllAuthorizer())
    agg = (await service.create("book", {"title": "B"}, ctx())).aggregate_id
    with pytest.raises(FieldNotWritableError):
        await service.create_item("book", agg, "deals", {"terms": {"approved_by": "agent-emma"}}, ctx(AGENT))
    with pytest.raises(FieldNotWritableError):
        await service.create_item("book", agg, "deals", {"terms": {"subtotal": 1}}, ctx(OWNER))
    created = await service.create_item("book", agg, "deals", {"terms": {"signed_at": "2026-09-27"}}, ctx(AGENT))
    deal, version = created.changed[0].id, created.version
    done = await service.update_item(
        "book",
        agg,
        "deals",
        deal,
        {"terms": {"note": "ok", "approved_by": "u-owner"}},
        ctx(OWNER, base_version=version),
    )
    assert done.changed[0].item["terms"]["approved_by"] == "u-owner"
    done = await service.update_item(
        "book", agg, "deals", deal, {"terms": {"note": "agent note"}}, ctx(AGENT, base_version=done.version)
    )
    assert done.changed[0].item["terms"]["note"] == "agent note"


def test_field_classes_inside_a_list_of_value_objects_are_refused_at_registration():
    """A list of value objects is replaced whole, so per-field classes inside it could not be enforced."""

    class Ledger(Item):
        entries: list[Terms] = Field(default_factory=list)

    class Books(Aggregate):
        title: str
        ledgers: list[Ledger] = Field(default_factory=list)

    with pytest.raises(ValueError, match="entries"):
        Domain("ledgers", roles=["owner"]).aggregate(Books, name="books")


def test_a_ref_inside_a_value_object_is_refused_at_registration():
    class Pointer(BaseModel):
        phase_id: str | None = open_field(None, ref="phases")

    class Step(Item):
        pointer: Pointer = Field(default_factory=Pointer)

    class Route(Aggregate):
        title: str
        phases: list[_Phase] = Field(default_factory=list)
        steps: list[Step] = Field(default_factory=list)

    with pytest.raises(ValueError, match="phase_id"):
        Domain("vo_refs", roles=["owner"]).aggregate(Route, name="route")


# --- 9: a transition that sets a guarded field must be restricted to roles that may write it -----------------


def _sign_off_domain(roles):
    class Offer(Item):
        lifecycle = Lifecycle(
            initial="draft", transitions=[Transition("sign", to="signed", sets=["approved_by"], roles=roles)]
        )
        status: str = "draft"
        approved_by: str | None = guarded(None, roles=["owner"])

    class Desk(Aggregate):
        title: str
        offers: list[Offer] = Field(default_factory=list)

    domain = Domain("sign_off", roles=["owner", "agent:author"])
    domain.aggregate(Desk, name="desk")
    return domain


@pytest.mark.parametrize("roles", [None, ["agent:author"], ["owner", "agent:author"]])
def test_a_transition_setting_a_guarded_field_needs_roles_within_the_fields_roles(roles):
    with pytest.raises(ValueError, match="approved_by"):
        _sign_off_domain(roles)


async def test_only_the_guarded_fields_roles_can_run_a_transition_that_sets_it():
    service = DomainService(_sign_off_domain(["owner"]), InMemoryStore(), AllowAllAuthorizer())
    desk = (await service.create("desk", {"title": "D"}, ctx())).aggregate_id
    offer = await service.create_item("desk", desk, "offers", {}, ctx())
    offer_id, version = offer.changed[0].id, offer.version
    with pytest.raises(TransitionNotAllowedError):
        await service.transition(
            "desk",
            desk,
            "sign",
            ctx(AGENT, base_version=version),
            collection="offers",
            item_id=offer_id,
            fields={"approved_by": "agent-emma"},
        )
    signed = await service.transition(
        "desk",
        desk,
        "sign",
        ctx(OWNER, base_version=version),
        collection="offers",
        item_id=offer_id,
        fields={"approved_by": "u-owner"},
    )
    assert signed.changed[0].item["approved_by"] == "u-owner"


# --- 6: a `restrict` archive policy holds whatever order dismissals and restores come in ---------------------


class Line(Item):
    title: str = "l"
    phase_id: str | None = open_field(None, ref="phases", on_archive="restrict")


class Schedule(Aggregate):
    title: str
    phases: list[_Phase] = Field(default_factory=list)
    lines: list[Line] = Field(default_factory=list)


_schedules = Domain("schedules", roles=["owner", "agent:author"])
_schedules.aggregate(Schedule, name="schedule")


async def _schedule_with_dismissed_phase():
    service = DomainService(_schedules, InMemoryStore(), AllowAllAuthorizer())
    agg = (await service.create("schedule", {"title": "S"}, ctx())).aggregate_id
    phase = (await service.create_item("schedule", agg, "phases", {}, ctx())).changed[0].id
    line = (await service.create_item("schedule", agg, "lines", {"phase_id": phase}, ctx())).changed[0].id
    await service.set_verdict("schedule", agg, "lines", line, "dismissed", ctx(AGENT))
    await service.set_verdict("schedule", agg, "phases", phase, "dismissed", ctx(AGENT))
    return service, agg, phase, line


async def test_restoring_a_referrer_whose_restrict_target_is_dismissed_is_refused():
    service, agg, _, line = await _schedule_with_dismissed_phase()
    with pytest.raises(RefBrokenError) as err:
        await service.set_verdict("schedule", agg, "lines", line, "kept", ctx(AGENT))
    assert err.value.field == "phase_id"
    assert (await service.get_item("schedule", agg, "lines", line, OWNER)).item["verdict"] == "dismissed"


async def test_a_kept_item_cannot_be_pointed_at_a_dismissed_restrict_target():
    service, agg, phase, _ = await _schedule_with_dismissed_phase()
    with pytest.raises(RefBrokenError):
        await service.create_item("schedule", agg, "lines", {"phase_id": phase}, ctx(AGENT))
    other = await service.create_item("schedule", agg, "lines", {}, ctx(AGENT))
    with pytest.raises(RefBrokenError):
        await service.update_item(
            "schedule", agg, "lines", other.changed[0].id, {"phase_id": phase}, ctx(AGENT, base_version=other.version)
        )


async def test_restoring_the_target_first_lets_the_referrer_come_back():
    service, agg, phase, line = await _schedule_with_dismissed_phase()
    await service.set_verdict("schedule", agg, "phases", phase, "kept", ctx(AGENT))
    restored = await service.set_verdict("schedule", agg, "lines", line, "kept", ctx(AGENT))
    assert restored.changed[0].item["verdict"] == "kept"


# --- 5: citation content_hash is the server's; a caller-sent hash never sticks --------------------------------


async def _cited(resolver):
    from tests.test_citations import _finding, _hunt, build, cite

    service = build(FakeClock(), resolver)
    hunt = await _hunt(service)
    return service, hunt, _finding, cite


async def test_resending_unchanged_claims_with_a_forged_hash_keeps_the_servers_hash():
    from tests.test_citations import TEXT, _read

    resolver = FakeSourceResolver()
    resolver.add("doc-1", "col-1", TEXT, content_hash="server-hash")
    service, hunt, _finding, cite = await _cited(resolver)
    item_id, created = await _finding(service, hunt, cite())
    forged = [{**cite(), "content_hash": "FORGED"}]
    await service.update_item(
        "hunt", hunt, "findings", item_id, {"citations": forged}, ctx(AGENT, base_version=created.version)
    )
    assert (await _read(service, hunt, item_id))["citations"][0]["content_hash"] == "server-hash"
    frames = await service.history("hunt", hunt, OWNER, item_id=item_id)
    assert (
        reduce_frames(await service.history("hunt", hunt, OWNER)) == (await service.get("hunt", hunt, OWNER)).aggregate
    )
    assert all(f.after["citations"][0]["content_hash"] == "server-hash" for f in frames)


async def test_a_pending_citation_never_stores_a_caller_sent_hash():
    from tests.test_citations import _read

    resolver = FakeSourceResolver()
    resolver.mark_pending("doc-1", "col-1")
    service, hunt, _finding, cite = await _cited(resolver)
    item_id, _ = await _finding(service, hunt, {**cite(), "content_hash": "FORGED"})
    item = await _read(service, hunt, item_id)
    assert item["citation_status"] == "pending_source" and item["citations"][0]["content_hash"] is None


# --- 2: completing a pending item is bound to the document that finished ingesting ---------------------------


async def test_a_completion_for_a_document_the_item_no_longer_cites_changes_nothing():
    from tests.test_citations import _read

    resolver = FakeSourceResolver()
    resolver.mark_pending("doc-B", "col-1")
    resolver.mark_pending("doc-C", "col-1")
    service, hunt, _finding, cite = await _cited(resolver)
    item_id, created = await _finding(service, hunt, cite("the sky is green", "doc-B"))
    await service.update_item(
        "hunt",
        hunt,
        "findings",
        item_id,
        {"citations": [cite("the sky is green", "doc-C")]},
        ctx(AGENT, base_version=created.version),
    )
    b_text = FakeSourceResolver.resolved("Report: the sky is green today.", content_hash="hashB")
    result = await service.complete_pending("hunt", hunt, item_id, {"doc-B": b_text}, ctx())
    assert any("doc-B" in w for w in result.warnings)
    item = await _read(service, hunt, item_id)
    assert item["citation_status"] == "pending_source"
    assert item["citations"][0]["document_id"] == "doc-C" and item["citations"][0]["content_hash"] is None


async def test_a_completion_must_name_the_document_it_is_for():
    resolver = FakeSourceResolver()
    resolver.mark_pending("doc-B", "col-1")
    service, hunt, _finding, cite = await _cited(resolver)
    item_id, _ = await _finding(service, hunt, cite("x", "doc-B"))
    with pytest.raises(ValidationFailedError):
        await service.complete_pending("hunt", hunt, item_id, FakeSourceResolver.resolved("x marks it"), ctx())


async def test_completing_one_document_of_a_two_source_item_resolves_the_other_from_the_resolver():
    from tests.test_citations import TEXT, _read

    resolver = FakeSourceResolver()
    resolver.add("doc-1", "col-1", TEXT)
    resolver.mark_pending("doc-B", "col-1")
    service, hunt, _finding, cite = await _cited(resolver)
    item_id, _ = await _finding(service, hunt, cite(), cite("the sky is green", "doc-B"))
    b_text = FakeSourceResolver.resolved("Report: the sky is green today.", content_hash="hashB")
    await service.complete_pending("hunt", hunt, item_id, {"doc-B": b_text}, ctx())
    item = await _read(service, hunt, item_id)
    assert item["citation_status"] == "recorded"
    assert [c["content_hash"] for c in item["citations"]][1] == "hashB"
