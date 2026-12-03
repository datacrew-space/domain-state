"""Test-only access to a real MongoDB replica set for `MongoStore`.

Set `DOMAIN_STATE_TEST_MONGO_URI` (e.g. `mongodb://127.0.0.1:27017/?replicaSet=rs0`) to run the mongo cases;
without it, or when the server does not answer, or when `pymongo` is not installed, they skip with the reason.
With `DOMAIN_STATE_REQUIRE_MONGO=1` (CI sets it) nothing skips: a missing or unreachable server makes every mongo
case fail. Each store gets its own throwaway database, dropped on teardown, so tests never see each other's rows.
`DOMAIN_STATE_TEST_MONGO_STANDALONE_URI` points at a standalone (no replica set) server for the refusal test.
"""

from __future__ import annotations

import asyncio
import importlib.util
import os
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest

URI_ENV = "DOMAIN_STATE_TEST_MONGO_URI"
STANDALONE_URI_ENV = "DOMAIN_STATE_TEST_MONGO_STANDALONE_URI"
REQUIRE_ENV = "DOMAIN_STATE_REQUIRE_MONGO"
URI = os.environ.get(URI_ENV)
STANDALONE_URI = os.environ.get(STANDALONE_URI_ENV)
REQUIRED = os.environ.get(REQUIRE_ENV) == "1"


def _unavailable_reason() -> str | None:
    if importlib.util.find_spec("pymongo") is None:
        return "pymongo not installed (install the `mongo` extra)"
    if not URI:
        return f"{URI_ENV} not set: no test MongoDB configured"

    async def probe() -> None:
        from pymongo import AsyncMongoClient

        client = AsyncMongoClient(URI, serverSelectionTimeoutMS=5000)
        try:
            await client.admin.command("hello")
        finally:
            await client.close()

    from pymongo.errors import PyMongoError

    try:
        asyncio.run(probe())
    except PyMongoError as exc:
        return f"test MongoDB at {URI_ENV} is unreachable: {type(exc).__name__}"
    return None


UNAVAILABLE = _unavailable_reason()

needs_mongo = pytest.mark.skipif(UNAVAILABLE is not None and not REQUIRED, reason=UNAVAILABLE or "")
"""Mark for a test that needs the test MongoDB. Under `DOMAIN_STATE_REQUIRE_MONGO=1` it never skips; the test
fails in `mongo_store` instead."""

MONGO = pytest.param("mongo", marks=[needs_mongo, pytest.mark.mongo])
"""The "mongo" store parameter."""


def fresh_database() -> str:
    return f"ds_test_{uuid.uuid4().hex[:12]}"


def _settings(database: str, **kwargs):
    from domain_state.stores.mongo import MongoSettings

    if UNAVAILABLE is not None:
        raise RuntimeError(f"MongoDB tests need a server: {UNAVAILABLE}")
    return MongoSettings(uri=URI, database=database, **kwargs)


@asynccontextmanager
async def mongo_store(database: str | None = None, *, setup: bool = True, **settings_kwargs) -> AsyncIterator:
    """A set-up `MongoStore` in a fresh database; the database is dropped and the client closed afterwards."""
    from pymongo import AsyncMongoClient

    from domain_state.stores.mongo import MongoStore

    database = database or fresh_database()
    store = MongoStore(_settings(database, **settings_kwargs))
    try:
        if setup:
            await store.setup()
        yield store
    finally:
        await store.close()
        client = AsyncMongoClient(URI, serverSelectionTimeoutMS=10000)
        try:
            await client.drop_database(database)
        finally:
            await client.close()
