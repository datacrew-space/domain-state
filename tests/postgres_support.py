"""Test-only access to a real Postgres for `PostgresStore`.

Set `DOMAIN_STATE_TEST_POSTGRES_DSN` (e.g. `postgresql://postgres:test@127.0.0.1:55432/domain_state_test`) to run
the postgres cases; without it, or when the server does not answer, or when `asyncpg` is not installed, they
skip with the reason. Each store gets its own throwaway schema, dropped on teardown, so tests never see each
other's rows and a shared server is left clean. See docs/design.md "Postgres store decisions".
"""

from __future__ import annotations

import asyncio
import importlib.util
import os
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest

DSN_ENV = "DOMAIN_STATE_TEST_POSTGRES_DSN"
DSN = os.environ.get(DSN_ENV)


def _unavailable_reason() -> str | None:
    if importlib.util.find_spec("asyncpg") is None:
        return "asyncpg not installed (install the `postgres` extra)"
    if not DSN:
        return f"{DSN_ENV} not set: no test Postgres configured"

    async def probe() -> None:
        import asyncpg

        conn = await asyncpg.connect(DSN, timeout=5)
        await conn.close()

    import asyncpg

    try:
        asyncio.run(probe())
    except (OSError, TimeoutError, asyncpg.PostgresError, asyncpg.InterfaceError) as exc:
        return f"test Postgres at {DSN_ENV} is unreachable: {type(exc).__name__}: {exc}"
    return None


UNAVAILABLE = _unavailable_reason()

needs_postgres = pytest.mark.skipif(UNAVAILABLE is not None, reason=UNAVAILABLE or "")
"""Mark for a test (or a `pytest.param`) that needs the test Postgres."""

POSTGRES = pytest.param("postgres", marks=[needs_postgres, pytest.mark.postgres])
"""The "postgres" store parameter, skipped with a reason when no test Postgres is available."""


def fresh_schema() -> str:
    return f"ds_test_{uuid.uuid4().hex[:12]}"


@asynccontextmanager
async def postgres_store(schema: str | None = None, **pool_kwargs) -> AsyncIterator:
    """A `PostgresStore` in a fresh schema; the schema is dropped and the pool closed afterwards. `pool_kwargs`
    go to the store (pool size, `server_settings`)."""
    import asyncpg

    from domain_state.stores.postgres import PostgresStore

    schema = schema or fresh_schema()
    store = PostgresStore(DSN, schema=schema, **pool_kwargs)
    try:
        yield store
    finally:
        await store.close()
        conn = await asyncpg.connect(DSN)
        try:
            await conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        finally:
            await conn.close()
