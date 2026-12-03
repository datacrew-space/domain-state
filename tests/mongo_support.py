"""Test-only access to a real MongoDB replica set for `MongoStore`.

Set `DOMAIN_STATE_TEST_MONGO_URI` (e.g. `mongodb://127.0.0.1:27017/?replicaSet=rs0`) to run the mongo cases;
without it, or when the server does not answer, or when `pymongo` is not installed, they skip with the reason.
With `DOMAIN_STATE_REQUIRE_MONGO=1` (CI sets it) nothing skips: a missing or unreachable server makes every mongo
case fail. Each store gets its own throwaway database, dropped on teardown, so tests never see each other's rows.
`DOMAIN_STATE_TEST_MONGO_STANDALONE_URI` points at a standalone (no replica set) server for the refusal test.
`DOMAIN_STATE_TEST_MONGO_AUTH_URI`, `_AUTH_ADMIN_URI` and `_AUTH_DATABASE` point at a replica set with access
control on: a login that has `readWrite` on that one database only, and an admin login for checks and cleanup.
The test MongoDB runs with `enableTestCommands`, so `failpoint` can make one command fail for the store's client.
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
AUTH_URI_ENV = "DOMAIN_STATE_TEST_MONGO_AUTH_URI"
AUTH_ADMIN_URI_ENV = "DOMAIN_STATE_TEST_MONGO_AUTH_ADMIN_URI"
AUTH_DATABASE_ENV = "DOMAIN_STATE_TEST_MONGO_AUTH_DATABASE"
REQUIRE_ENV = "DOMAIN_STATE_REQUIRE_MONGO"
URI = os.environ.get(URI_ENV)
STANDALONE_URI = os.environ.get(STANDALONE_URI_ENV)
AUTH_URI = os.environ.get(AUTH_URI_ENV)
AUTH_ADMIN_URI = os.environ.get(AUTH_ADMIN_URI_ENV)
AUTH_DATABASE = os.environ.get(AUTH_DATABASE_ENV)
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


def settings_for(database: str, *, uri_suffix: str = "", **kwargs):
    """`MongoSettings` for the test server; `uri_suffix` (for example `"&w=1"`) is appended to its URI."""
    from domain_state.stores.mongo import MongoSettings

    if UNAVAILABLE is not None:
        raise RuntimeError(f"MongoDB tests need a server: {UNAVAILABLE}")
    return MongoSettings(uri=f"{URI}{uri_suffix}", database=database, **kwargs)


@asynccontextmanager
async def failpoint(commands: list[str], *, mode: object = "alwaysOn", **data: object) -> AsyncIterator[None]:
    """Make `commands` fail on the connections of the store's client only (`appName` `domain-state`; the helper's
    own and the teardown clients are not touched). `data` is the `failCommand` data, e.g. `closeConnection=True`,
    `errorCode=13` or `writeConcernError={...}`. The failpoint is switched off on exit."""
    from pymongo import AsyncMongoClient

    client = AsyncMongoClient(URI, serverSelectionTimeoutMS=10000, appname="failpoint-control")
    try:
        await client.admin.command(
            "configureFailPoint",
            "failCommand",
            mode=mode,
            data={"failCommands": commands, "appName": "domain-state", **data},
        )
        try:
            yield
        finally:
            await client.admin.command("configureFailPoint", "failCommand", mode="off")
    finally:
        await client.close()


async def end_open_transactions() -> None:
    """Make the server drop every open session, and with them the transactions a failed commit left behind.
    When a commit's outcome is unknown the driver cannot abort it, so the server keeps its locks until
    `transactionLifetimeLimitSeconds` (60 s) passes, which would block a replay of the commit and the
    `drop_database` of the test's teardown for that long."""
    from pymongo import AsyncMongoClient

    client = AsyncMongoClient(URI, serverSelectionTimeoutMS=10000, appname="kill-sessions")
    try:
        await client.admin.command("killAllSessions", [])
    finally:
        await client.close()


@asynccontextmanager
async def mongo_store(
    database: str | None = None, *, setup: bool = True, store_class: type | None = None, **settings_kwargs
) -> AsyncIterator:
    """A set-up `MongoStore` (or `store_class`, a subclass) in a fresh database; the database is dropped and the
    client closed afterwards."""
    from pymongo import AsyncMongoClient

    from domain_state.stores.mongo import MongoStore

    database = database or fresh_database()
    store = (store_class or MongoStore)(settings_for(database, **settings_kwargs))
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
