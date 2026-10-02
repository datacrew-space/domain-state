"""Shared helpers for the store-backed ledger tests: a database that can be reopened (a restart), handlers over it,
and mdrag clients that are slow, gated, or lose a response."""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass

import httpx

from domain_state.mdrag import (
    CitationMirrorHandler,
    MdragClient,
    MdragCredential,
    MirrorCaller,
    StoreDeadLetters,
    StoreMirrorLedger,
)
from domain_state.ports import OutboxEntry
from tests.mdrag.fake_mdrag import APP_CREDENTIAL, READER_TOKEN, FakeMdrag
from tests.mdrag.test_mirror import KIND
from tests.postgres_support import DSN

INGEST = "/api/v1/ingest/annotation"


@dataclass
class Opened:
    store: object
    ledger: StoreMirrorLedger
    dead_letters: StoreDeadLetters


class Database:
    """One database that can be opened again, as a restarted host does. `kind` is "sqlite" or "postgres"."""

    def __init__(self, kind: str, open_store: Callable[..., object], *, path: str = "", schema: str = "") -> None:
        self.kind = kind
        self._open_store = open_store
        self._path = path
        self._schema = schema
        self._opened: list[object] = []

    def store(self, **pool_kwargs: object) -> object:
        store = self._open_store(**pool_kwargs)
        self._opened.append(store)
        return store

    async def open(self, *, lease_seconds: float | None = None) -> Opened:
        store = self.store()
        kw = {} if lease_seconds is None else {"lease_seconds": lease_seconds}
        return Opened(store, StoreMirrorLedger(store, **kw), StoreDeadLetters(store))

    @asynccontextmanager
    async def writes_blocked(self) -> AsyncIterator[None]:
        """Hold off every lease write from another connection until the block exits, so a lease attempt made
        meanwhile is in flight in the database (a worker thread on SQLite, the server on Postgres)."""
        if self.kind == "sqlite":
            conn = sqlite3.connect(self._path, isolation_level=None)
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield
            finally:
                conn.execute("ROLLBACK")
                conn.close()
        else:
            import asyncpg

            conn = await asyncpg.connect(DSN, server_settings={"search_path": f'"{self._schema}"'})
            tx = conn.transaction()
            await tx.start()
            await conn.execute("LOCK TABLE ds_mirror_locks IN ACCESS EXCLUSIVE MODE")
            try:
                yield
            finally:
                await tx.rollback()
                await conn.close()

    async def close_all(self) -> None:
        for store in self._opened:
            result = store.close()
            if asyncio.iscoroutine(result):
                await result


def handler_over(
    fake: FakeMdrag, opened: Opened, client: MdragClient | None = None, *, app_credential=APP_CREDENTIAL
) -> CitationMirrorHandler:
    async def caller(_entry: OutboxEntry) -> MirrorCaller:
        return MirrorCaller(
            credential=MdragCredential(bearer=READER_TOKEN, app_credential=app_credential), principal_id="p_7f3a"
        )

    fake.writable.add("col-mirror")
    return CitationMirrorHandler(
        client or MdragClient(fake.client()),
        kind=KIND,
        collection_id="col-mirror",
        caller=caller,
        annotator_version="r1",
        ledger=opened.ledger,
        dead_letters=opened.dead_letters,
    )


def client_around(fake: FakeMdrag, before_ingest=None, after_ingest=None) -> MdragClient:
    """The fake, with optional async hooks around `POST /ingest/annotation`. `after_ingest` runs once mdrag has
    committed the Annotation; it may raise to lose the response."""

    async def handle(request: httpx.Request) -> httpx.Response:
        is_ingest = request.url.path == INGEST
        if is_ingest and before_ingest is not None:
            await before_ingest(request)
        response = await fake._handle(request)
        if is_ingest and after_ingest is not None:
            await after_ingest(request)
        return response

    return MdragClient(httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url="http://mdrag.test"))


def slow_ingest_client(fake: FakeMdrag, delay: float = 0.1) -> MdragClient:
    return client_around(fake, before_ingest=lambda _r: asyncio.sleep(delay))


def lost_response_client(fake: FakeMdrag) -> MdragClient:
    """mdrag commits the Annotation, then the response is lost (a read timeout)."""

    async def lose(request: httpx.Request) -> None:
        raise httpx.ReadTimeout("response lost", request=request)

    return client_around(fake, after_ingest=lose)
