"""DB test fixtures — see CLAUDE.md's Testing section.

Point TEST_DATABASE_URL at a throwaway local Postgres. This module runs
schema.sql's `DROP TABLE ... CASCADE` against it once per test session,
so it must never be the same database as DATABASE_URL.

If TEST_DATABASE_URL isn't set, every test that needs `conn` skips with a
clear reason instead of failing — this repo's sandbox has no local
Postgres to run against.
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

import psycopg
import pytest
import pytest_asyncio
from dotenv import load_dotenv
from psycopg.rows import dict_row

# Async psycopg refuses to run on Windows' default ProactorEventLoop — it
# needs SelectorEventLoop. Must be set before pytest-asyncio creates its
# event loop, so this runs at import time, not inside a fixture.
if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

# Picks up TEST_DATABASE_URL (and friends) from .env, same as __main__.py —
# without this, DB-backed tests always skip unless the shell has the var
# exported manually.
load_dotenv()

SCHEMA_SQL = (Path(__file__).resolve().parent.parent / "schema.sql").read_text()


class _Rollback(Exception):
    """Sentinel used to force-rollback the per-test transaction below."""


def _test_database_url() -> str:
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip(
            "TEST_DATABASE_URL not set — point it at a disposable local "
            "Postgres to run DB-backed tests (see .env.example)"
        )
    return url


@pytest.fixture(scope="session")
def _schema() -> None:
    """Build the schema once per test session (schema.sql is DROP-then-CREATE)."""
    url = _test_database_url()
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(SCHEMA_SQL)


@pytest_asyncio.fixture
async def conn(_schema: None):
    """One connection per test, in a transaction that's always rolled back."""
    url = _test_database_url()
    connection = await psycopg.AsyncConnection.connect(url, row_factory=dict_row)
    try:
        try:
            async with connection.transaction():
                yield connection
                raise _Rollback()
        except _Rollback:
            pass
    finally:
        await connection.close()
