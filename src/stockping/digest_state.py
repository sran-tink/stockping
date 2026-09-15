"""Queries against the `digest_state` singleton row — one repo module per
table, see CLAUDE.md's Project Layout section.

KIV.md's now-settled "/digest is pull-only" decision (option b): `/digest`
stays a PIC-pull command, and the evaluator also pushes it once a day,
riding the existing 60-second tick instead of a second scheduled job
(architecture.md §3). This table just remembers whether today's push has
already gone out.
"""

from __future__ import annotations

from datetime import date

from psycopg import AsyncConnection


async def get_last_digest_sent_on(conn: AsyncConnection) -> date | None:
    async with conn.cursor() as cur:
        await cur.execute("SELECT last_sent_on FROM digest_state WHERE id = 1")
        row = await cur.fetchone()
    return row["last_sent_on"] if row is not None else None


async def set_last_digest_sent_on(conn: AsyncConnection, sent_on: date) -> None:
    await conn.execute("UPDATE digest_state SET last_sent_on = %s WHERE id = 1", (sent_on,))
