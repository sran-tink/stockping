"""Queries against the `workers` table.

One repo module per table is the pattern here — see CLAUDE.md's Project
Layout section. `items.py`, `transactions.py` etc. follow the same shape
as later milestones need them.
"""

from __future__ import annotations

from dataclasses import dataclass

from psycopg import AsyncConnection


@dataclass(frozen=True)
class Worker:
    id: int
    telegram_id: int
    name: str
    role: str
    is_active: bool


async def get_active_pic(conn: AsyncConnection) -> Worker | None:
    """The single active PIC, or None if none is registered yet.

    KIV.md #2 (now settled — see bot-spec.md §4): v1 assumes exactly one
    active PIC, enforced by a partial unique index on workers, so this
    query can never return more than one candidate row.
    """
    async with conn.cursor() as cur:
        await cur.execute(
            """
            SELECT id, telegram_id, name, role, is_active
            FROM workers
            WHERE role = 'pic' AND is_active
            """
        )
        row = await cur.fetchone()
    return Worker(**row) if row is not None else None


async def telegram_id_exists(conn: AsyncConnection, telegram_id: int) -> bool:
    """Checked before /adduser inserts, regardless of is_active — telegram_id
    stays unique across deactivated workers too (workers.telegram_id's
    UNIQUE constraint)."""
    async with conn.cursor() as cur:
        await cur.execute("SELECT 1 FROM workers WHERE telegram_id = %s", (telegram_id,))
        return await cur.fetchone() is not None


async def insert_worker(conn: AsyncConnection, *, telegram_id: int, name: str, role: str) -> Worker:
    """/adduser (KIV.md's now-settled worker-onboarding item). Callers must
    pre-check telegram_id_exists and, for role='pic', get_active_pic — see
    handlers/pic.py — so this never has to translate a constraint
    violation into a friendly reply."""
    async with conn.cursor() as cur:
        await cur.execute(
            """
            INSERT INTO workers (telegram_id, name, role)
            VALUES (%s, %s, %s)
            RETURNING id, telegram_id, name, role, is_active
            """,
            (telegram_id, name, role),
        )
        row = await cur.fetchone()
    return Worker(**row)


async def get_worker_by_telegram_id(conn: AsyncConnection, telegram_id: int) -> Worker | None:
    """Look up an active worker by their Telegram user id.

    Returns None for both "never registered" and "deactivated" — every
    v1 caller (the registration gate) treats the two the same way, so
    there's no reason to distinguish them here.
    """
    async with conn.cursor() as cur:
        await cur.execute(
            """
            SELECT id, telegram_id, name, role, is_active
            FROM workers
            WHERE telegram_id = %s AND is_active
            """,
            (telegram_id,),
        )
        row = await cur.fetchone()
    return Worker(**row) if row is not None else None
