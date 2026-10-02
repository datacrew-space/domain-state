from collections.abc import AsyncIterator

import pytest

from tests.mdrag.fake_mdrag import FakeMdrag
from tests.postgres_support import DSN, POSTGRES, fresh_schema

KIND = "research.citation"


@pytest.fixture
def fake() -> FakeMdrag:
    """mdrag as the mirror sees it: the plugin's kind is owned, so writing it needs the app credential."""
    return FakeMdrag(owned_kinds={KIND})


@pytest.fixture(params=["sqlite", POSTGRES])
async def database(request, tmp_path) -> AsyncIterator:
    """One SQLite file or one Postgres schema, opened as many times as a test likes (each open is a restart)."""
    from tests.mdrag.durable_support import Database

    if request.param == "sqlite":
        from domain_state.stores.sqlite import SqliteStore

        path = str(tmp_path / "ds.db")
        db = Database("sqlite", lambda **_: SqliteStore(path), path=path)
        yield db
        await db.close_all()
    else:
        import asyncpg

        from domain_state.stores.postgres import PostgresStore

        schema = fresh_schema()
        db = Database("postgres", lambda **kw: PostgresStore(DSN, schema=schema, **kw), schema=schema)
        yield db
        await db.close_all()
        conn = await asyncpg.connect(DSN)
        try:
            await conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        finally:
            await conn.close()
