"""Async Postgres access — one shared pool for bot handlers and the evaluator.

See CLAUDE.md's Database section: every query goes through this pool's
`connection()` context manager. Never sync psycopg, never
`asyncio.to_thread()` wrapping it — that's the pattern this project
specifically avoids (see KIV.md's now-resolved DB-access-style decision).
"""

from __future__ import annotations

from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool


def create_pool(database_url: str) -> AsyncConnectionPool:
    """Build the pool without opening it.

    Callers must `await pool.open()` (done in __main__'s post_init, so it
    runs on the same event loop python-telegram-bot's run_polling creates)
    and `await pool.close()` on shutdown.
    """
    return AsyncConnectionPool(
        conninfo=database_url,
        kwargs={"row_factory": dict_row, "autocommit": True},
        open=False,
    )
