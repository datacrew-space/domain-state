"""Second review of PR #12: concurrent delivery, bare 403s, what is permanent, a vanished Annotation."""

from __future__ import annotations

import asyncio

import httpx
import pytest

from domain_state.citations import NotFound
from domain_state.mdrag import MdragClient, MdragSourceResolver
from domain_state.mdrag.errors import MdragKindRefusedError
from tests.conftest import ctx
from tests.mdrag.test_end_to_end import credential_for
from tests.mdrag.test_mirror import citation, entry, handler_for

TEXT = "Tile adhesive needs 24 hours to cure before grouting."


def live(fake) -> list[str]:
    return sorted(x["annotates"][0]["quotation"] for x in fake.live_annotations())


def client_with(fake, hook) -> MdragClient:
    """The fake, with `hook(request)` able to answer first (return a Response) or delay (return None)."""

    async def handle(request):
        return await hook(request) or await fake._handle(request)

    return MdragClient(httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url="http://mdrag.test"))


async def test_a_stale_upsert_racing_a_withdraw_ends_archived_with_the_ledger_at_the_newer_version(fake):
    doc = fake.add_document(TEXT)
    c = citation(doc)

    async def slow_ingest(request):
        if request.url.path == "/api/v1/ingest/annotation":
            await asyncio.sleep(0.05)

    handler = handler_for(fake)
    handler._client = client_with(fake, slow_ingest)
    async with asyncio.timeout(10):
        await asyncio.gather(
            handler.handle(entry("upsert", c, version=1)), handler.handle(entry("withdraw", c, version=2))
        )

    assert live(fake) == []
    record = await handler.ledger.get(entry("upsert", c).key)
    assert record.version == 2 and record.action == "withdraw"


async def test_an_unreadable_collection_is_not_found_when_mdrag_answers_a_bare_403():
    from tests.mdrag.fake_mdrag import FakeMdrag

    fake = FakeMdrag(readable=set())
    doc = fake.add_document(TEXT, collection_id="col-1")
    got = await MdragSourceResolver(MdragClient(fake.client()), credential_for).resolve(doc, "col-1", ctx())
    assert isinstance(got, NotFound)


async def test_a_get_403_that_names_an_app_is_raised_not_hidden(fake):
    doc = fake.add_document(TEXT)

    async def disabled(request):
        if request.method == "GET":
            return httpx.Response(403, json={"detail": "app disabled", "error_code": "app_disabled"})

    with pytest.raises(MdragKindRefusedError):
        await MdragSourceResolver(client_with(fake, disabled), credential_for).resolve(doc, "col-1", ctx())


async def test_a_temporarily_disabled_app_is_retried_not_dead_lettered(fake):
    doc = fake.add_document(TEXT)

    async def disabled(request):
        if request.method == "POST":
            return httpx.Response(403, json={"detail": "app disabled", "error_code": "app_disabled", "trace_id": "t"})

    handler = handler_for(fake)
    handler._client = client_with(fake, disabled)
    with pytest.raises(MdragKindRefusedError):
        await handler.handle(entry("upsert", citation(doc)))
    assert handler.dead_letters.letters == []


async def test_a_withdraw_whose_annotation_is_already_gone_counts_as_withdrawn(fake):
    doc = fake.add_document(TEXT)
    c = citation(doc)
    handler = handler_for(fake)
    await handler.handle(entry("upsert", c))
    fake.rows.pop(next(iter(fake.annotations)))  # purged on mdrag's side

    await handler.handle(entry("withdraw", c, version=2))  # must not raise: the archive 404s

    assert (await handler.ledger.get(entry("upsert", c).key)).action == "withdraw"
