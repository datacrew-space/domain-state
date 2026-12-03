"""Listing a caller's own aggregates through the service, on every store (issue: list the caller's own aggregates).

Ownership is the verified `actor_id` that created the aggregate; there is no email anywhere. The cursor is opaque
and bound to the caller and the kind, and the query is always filtered by the caller, so a guessed or borrowed
cursor can never reach another caller's rows."""

from __future__ import annotations

import base64
import json
import uuid
from datetime import timedelta

import pytest

from domain_state._listing import ListSummaryWarning, _binding
from domain_state.errors import ListingNotSupportedError, NotListableError, ValidationFailedError
from domain_state.frames import AggregateCreated
from domain_state.ops import OpContext
from domain_state.ports import AllowAllAuthorizer, Commit, ListingStore
from domain_state.service import DomainService
from domain_state.stores.memory import InMemoryStore
from domain_state.types import ActorKind, ActorRef, Principal
from tests import listing_domain
from tests.conftest import AGENT, EDITOR, OWNER, FakeClock


def ctx(principal: Principal, **kwargs) -> OpContext:
    return OpContext(principal=principal, op_id=uuid.uuid4().hex, **kwargs)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def grill(every_store, clock) -> DomainService:
    return DomainService(listing_domain.domain, every_store, AllowAllAuthorizer(), clock=clock)


async def make(service: DomainService, clock: FakeClock, principal: Principal, title: str, kind="session") -> str:
    clock.advance(minutes=1)
    data = {"title": title} if kind == "session" else {"body": title} if kind == "report" else {"text": title}
    return (await service.create(kind, data, ctx(principal))).aggregate_id


async def test_a_caller_lists_only_the_aggregates_they_created(grill, clock):
    mine = await make(grill, clock, OWNER, "mine")
    await make(grill, clock, EDITOR, "theirs")
    page = await grill.list_own("session", OWNER)
    assert [row.id for row in page.items] == [mine]
    theirs = await grill.list_own("session", EDITOR)
    assert [row.summary["title"] for row in theirs.items] == ["theirs"]
    assert mine not in [row.id for row in theirs.items]


async def test_a_caller_with_nothing_gets_an_empty_page(grill):
    page = await grill.list_own("session", OWNER)
    assert (page.items, page.next_cursor) == ([], None)


async def test_a_row_has_id_kind_times_and_the_declared_summary_and_never_the_state(grill, clock):
    created = await grill.create("session", {"title": "Hello", "private_notes": "private"}, ctx(OWNER))
    (row,) = (await grill.list_own("session", OWNER)).items
    assert row.id == created.aggregate_id
    assert row.kind == "session"
    assert row.created_at == row.updated_at == clock.now()
    assert row.summary == {"title": "Hello", "status": "open", "turn_count": 0}
    assert "private" not in row.model_dump_json()
    assert set(row.model_dump()) == {"id", "kind", "created_at", "updated_at", "summary"}


async def test_newest_activity_first_and_a_write_moves_the_row_to_the_top(grill, clock):
    first = await make(grill, clock, OWNER, "first")
    second = await make(grill, clock, OWNER, "second")
    assert [r.id for r in (await grill.list_own("session", OWNER)).items] == [second, first]
    clock.advance(minutes=5)
    await grill.create_item("session", first, "turns", {"title": "t"}, ctx(OWNER))
    rows = (await grill.list_own("session", OWNER)).items
    assert [r.id for r in rows] == [first, second]
    assert rows[0].summary["turn_count"] == 1
    assert rows[0].created_at < rows[0].updated_at == clock.now()


async def test_pages_follow_the_cursor_and_a_write_between_pages_repeats_nothing(grill, clock):
    ids = [await make(grill, clock, OWNER, f"s{i}") for i in range(5)]
    newest_first = list(reversed(ids))
    page = await grill.list_own("session", OWNER, limit=2)
    assert [r.id for r in page.items] == newest_first[:2]
    assert page.next_cursor is not None
    clock.advance(minutes=9)
    await grill.create_item("session", ids[3], "turns", {"title": "t"}, ctx(OWNER))  # already listed: jumps to the top
    await grill.create_item("session", ids[0], "turns", {"title": "t"}, ctx(OWNER))  # not yet listed: jumps too
    seen = [r.id for r in page.items]
    while page.next_cursor is not None:
        page = await grill.list_own("session", OWNER, limit=2, cursor=page.next_cursor)
        seen.extend(r.id for r in page.items)
    assert len(seen) == len(set(seen))
    assert set(seen) <= set(ids)
    assert set(newest_first[:2]) <= set(seen)
    assert {ids[2], ids[1]} <= set(seen)


async def test_the_last_page_has_no_cursor_and_an_exact_fit_does_not_invent_one(grill, clock):
    for i in range(4):
        await make(grill, clock, OWNER, f"s{i}")
    page = await grill.list_own("session", OWNER, limit=2)
    page = await grill.list_own("session", OWNER, limit=2, cursor=page.next_cursor)
    assert len(page.items) == 2
    assert page.next_cursor is None


async def test_the_page_size_is_capped(every_store, clock):
    service = DomainService(listing_domain.domain, every_store, AllowAllAuthorizer(), clock=clock, max_list_limit=3)
    for i in range(5):
        await make(service, clock, OWNER, f"s{i}")
    page = await service.list_own("session", OWNER, limit=1000)
    assert len(page.items) == 3
    assert page.next_cursor is not None
    with pytest.raises(ValidationFailedError):
        await service.list_own("session", OWNER, limit=0)


async def test_another_callers_cursor_is_refused_and_leaks_nothing(grill, clock):
    for i in range(3):
        await make(grill, clock, OWNER, f"o{i}")
    theirs = await make(grill, clock, EDITOR, "e0")
    stolen = (await grill.list_own("session", OWNER, limit=1)).next_cursor
    assert stolen is not None
    with pytest.raises(ValidationFailedError) as refused:
        await grill.list_own("session", EDITOR, limit=10, cursor=stolen)
    assert refused.value.field == "cursor"
    assert [r.id for r in (await grill.list_own("session", EDITOR)).items] == [theirs]


@pytest.mark.parametrize("cursor", ["", "not-a-cursor", "e30", "eyJ0IjoxfQ", "A" * 400])
async def test_a_malformed_cursor_is_refused_the_same_way(grill, clock, cursor):
    await make(grill, clock, OWNER, "x")
    with pytest.raises(ValidationFailedError) as refused:
        await grill.list_own("session", OWNER, cursor=cursor)
    assert refused.value.field == "cursor"


async def test_a_cursor_from_one_kind_is_refused_for_another(grill, clock):
    for i in range(2):
        await make(grill, clock, OWNER, f"s{i}")
        clock.advance(minutes=1)
        await grill.create("note", {"body": f"n{i}"}, ctx(OWNER))
    cursor = (await grill.list_own("session", OWNER, limit=1)).next_cursor
    assert cursor is not None
    with pytest.raises(ValidationFailedError):
        await grill.list_own("note", OWNER, cursor=cursor)
    assert len((await grill.list_own("note", OWNER)).items) == 2


async def test_a_kind_that_is_not_declared_listable_cannot_be_listed_and_never_shows_up(grill, clock):
    await make(grill, clock, OWNER, "private words", kind="draft")
    session = await make(grill, clock, OWNER, "s")
    with pytest.raises(NotListableError):
        await grill.list_own("draft", OWNER)
    page = await grill.list_own("session", OWNER)
    assert [r.id for r in page.items] == [session]
    assert "private words" not in page.model_dump_json()


async def test_the_authorizer_still_decides_which_rows_the_caller_may_read(every_store, clock):
    class DenyTitled:
        async def can_read(self, principal, meta):
            return meta.id is None or meta.id != self.hidden

        async def can_write(self, principal, meta):
            return True

    deny = DenyTitled()
    service = DomainService(listing_domain.domain, every_store, deny, clock=clock)
    shown = await make(service, clock, OWNER, "shown")
    deny.hidden = await make(service, clock, OWNER, "hidden")
    assert [r.id for r in (await service.list_own("session", OWNER)).items] == [shown]


async def test_an_agent_created_aggregate_has_no_owner_so_it_is_listed_for_nobody(grill, clock):
    made = await make(grill, clock, AGENT, "robot")
    assert (await grill.list_own("session", AGENT)).items == []
    assert made not in [r.id for r in (await grill.list_own("session", OWNER)).items]


async def test_an_imported_aggregate_is_owned_by_the_importer(grill, clock):
    data = {"id": "imported-1", "title": "Imported", "status": "open", "private_notes": "", "turns": []}
    await grill.import_aggregate("session", data, ctx(OWNER))
    assert [r.id for r in (await grill.list_own("session", OWNER)).items] == ["imported-1"]


async def test_a_database_made_before_listing_appears_after_the_documented_backfill(every_store, grill, clock):
    human = ActorRef(actor_id=OWNER.actor_id, actor_kind=ActorKind.human, role="owner")
    state = {"id": "legacy", "scope_id": None, "schema_version": 1, "title": "Old", "status": "open",
             "private_notes": "", "turns": []}  # fmt: skip
    created_at = clock.now() - timedelta(days=30)
    await every_store.commit(
        Commit(
            aggregate_id="legacy",
            aggregate_type="session",
            scope_id=None,
            expected_version=None,
            new_version=1,
            state=state,
            frames=[
                AggregateCreated(
                    aggregate_id="legacy", version=1, seq=0, op_id="o", actor=human, ai_assisted=False,
                    after=state, at=created_at,
                )
            ],
            op_record=None,
        )
    )  # fmt: skip
    assert (await grill.list_own("session", OWNER)).items == []
    report = await grill.backfill_listing()
    assert (report.updated, report.skipped) == (1, 0)
    (row,) = (await grill.list_own("session", OWNER)).items
    assert (row.id, row.created_at, row.updated_at, row.summary["title"]) == ("legacy", created_at, created_at, "Old")
    assert (await grill.list_own("session", EDITOR)).items == []


async def test_a_row_whose_summary_cannot_be_built_is_listed_without_one_and_the_rest_still_list(grill, clock):
    fine = await make(grill, clock, OWNER, "fine", kind="report")
    huge = await make(grill, clock, OWNER, "x" * 3000, kind="report")
    with pytest.warns(ListSummaryWarning, match=huge):
        page = await grill.list_own("report", OWNER)
    rows = {r.id: r for r in page.items}
    assert set(rows) == {fine, huge}
    assert rows[fine].summary == {"body": "fine"}
    assert rows[huge].summary is None


async def test_a_hand_built_cursor_with_a_date_out_of_range_is_the_documented_validation_error(grill, clock):
    await make(grill, clock, OWNER, "a")
    for stamp in ("0001-01-01T00:00:00+23:00", "9999-12-31T23:59:59-23:00", "0001-01-01T00:00:00+00:00"):
        body = {"t": stamp, "i": "x", "b": _binding(OWNER.actor_id, "session")}
        cursor = base64.urlsafe_b64encode(json.dumps(body).encode()).decode().rstrip("=")
        with pytest.raises(ValidationFailedError) as err:
            await grill.list_own("session", OWNER, cursor=cursor)
        assert err.value.field == "cursor"


class PlainStore:
    """A store that implements only the core `Store` port, like a plugin written before listing existed."""

    def __init__(self, inner) -> None:
        self._inner = inner
        for name in ("load", "commit", "get_op_record", "read_frames", "history"):
            setattr(self, name, getattr(inner, name))


async def test_a_store_without_listing_fails_with_a_named_error_and_still_writes(clock):
    store = PlainStore(InMemoryStore())
    assert not isinstance(store, ListingStore)
    service = DomainService(listing_domain.domain, store, AllowAllAuthorizer(), clock=clock)
    created = await service.create("session", {"title": "x"}, ctx(OWNER))
    assert (await service.get("session", created.aggregate_id, OWNER)).version == 1
    with pytest.raises(ListingNotSupportedError) as err:
        await service.list_own("session", OWNER)
    assert "PlainStore" in str(err.value)
    with pytest.raises(ListingNotSupportedError):
        await service.backfill_listing()
