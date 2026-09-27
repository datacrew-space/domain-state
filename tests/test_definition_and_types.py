"""Registration errors surface at import time; ids, errors and the event sink behave as documented."""

from __future__ import annotations

import pytest
from pydantic import Field

from domain_state.definition import Domain
from domain_state.errors import VersionConflictError
from domain_state.fields import guarded, open_field
from domain_state.model import Aggregate, Item, Lifecycle, Transition
from domain_state.ports import AllowAllAuthorizer
from domain_state.service import DomainService
from domain_state.types import new_ulid
from examples import estimate_domain
from tests.conftest import OWNER, ctx


class Thing(Item):
    title: str
    owner_note: str | None = guarded(None, roles=["boss"])


class Box(Aggregate):
    title: str
    things: list[Thing] = Field(default_factory=list)


def test_undeclared_roles_are_rejected_at_registration():
    with pytest.raises(ValueError, match="undeclared roles"):
        Domain("d", roles=["owner"]).aggregate(Box, name="box")


def test_elevated_verbs_must_list_roles():
    box = Domain("d", roles=["owner", "boss"]).aggregate(Box, name="box")
    with pytest.raises(ValueError, match="elevated"):
        box.verb("promote", collection="things", elevated=True)(lambda draft, args: None)


def test_refs_and_lifecycles_must_name_real_things():
    class Bad(Item):
        other: str | None = open_field(None, ref="nowhere")

    class BadBox(Aggregate):
        bads: list[Bad] = Field(default_factory=list)

    with pytest.raises(ValueError, match="unknown collection"):
        Domain("d", roles=["owner"]).aggregate(BadBox, name="bad")

    class NoStatus(Item):
        lifecycle = Lifecycle(initial="a", transitions=[Transition("go", to="b")])

    class LcBox(Aggregate):
        items: list[NoStatus] = Field(default_factory=list)

    with pytest.raises(ValueError, match="missing field"):
        Domain("d", roles=["owner"]).aggregate(LcBox, name="lc")


def test_ids_are_26_chars_and_time_sortable():
    first, second = new_ulid(1_000), new_ulid(2_000)
    assert len(first) == 26 and first < second


def test_error_payload_matches_the_envelope_fields():
    err = VersionConflictError("stale", current_version=4, current_items=[], touched_items_changed=False)
    body = err.payload()
    assert body["code"] == "version_conflict" and body["retryable"] is True and body["current_version"] == 4
    assert body["details"]["touched_items_changed"] is False
    assert err.http_status == 409


class RecordingSink:
    def __init__(self) -> None:
        self.batches = []

    async def publish(self, frames) -> None:
        self.batches.append(frames)


async def test_event_sink_gets_frames_after_commit_but_not_for_dry_runs(store, clock):
    sink = RecordingSink()
    service = DomainService(estimate_domain.domain, store, AllowAllAuthorizer(), clock=clock, event_sink=sink)
    agg = (await service.create("estimate", {"title": "K"}, ctx())).aggregate_id
    await service.create_item("estimate", agg, "line_items", {"title": "T"}, ctx(dry_run=True))
    await service.create_item("estimate", agg, "line_items", {"title": "T"}, ctx())
    assert [[f.type for f in batch] for batch in sink.batches] == [["aggregate_created"], ["item_created"]]
    assert (await service.get("estimate", agg, OWNER)).version == 2
