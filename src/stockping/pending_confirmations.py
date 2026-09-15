"""Queries against `pending_confirmations` — scratch state for the /use Y/N
confirm flow (bot-spec.md §4a, data-model.md's pending_confirmations table).

Not part of the ledger — never referenced by transactions. One row per
sender; a new pending action from the same sender overwrites the old one.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from psycopg import AsyncConnection

# Rows older than this are treated as expired — data-model.md's "~2 min" rule.
CONFIRMATION_TTL = "2 minutes"


@dataclass(frozen=True)
class PendingConfirmation:
    telegram_id: int
    item_id: int
    qty: Decimal
    note: str | None
    created_at: datetime


async def upsert_pending_confirmation(
    conn: AsyncConnection,
    *,
    telegram_id: int,
    item_id: int,
    qty: Decimal,
    note: str | None,
) -> None:
    await conn.execute(
        """
        INSERT INTO pending_confirmations (telegram_id, item_id, qty, note, created_at)
        VALUES (%s, %s, %s, %s, now())
        ON CONFLICT (telegram_id) DO UPDATE SET
            item_id = excluded.item_id,
            qty = excluded.qty,
            note = excluded.note,
            created_at = excluded.created_at
        """,
        (telegram_id, item_id, qty, note),
    )


async def get_pending_confirmation(conn: AsyncConnection, telegram_id: int) -> PendingConfirmation | None:
    """The sender's pending confirmation, or None if there isn't one or it expired."""
    async with conn.cursor() as cur:
        await cur.execute(
            f"""
            SELECT telegram_id, item_id, qty, note, created_at
            FROM pending_confirmations
            WHERE telegram_id = %s AND created_at > now() - interval '{CONFIRMATION_TTL}'
            """,
            (telegram_id,),
        )
        row = await cur.fetchone()
    return PendingConfirmation(**row) if row is not None else None


async def delete_pending_confirmation(conn: AsyncConnection, telegram_id: int) -> None:
    await conn.execute(
        "DELETE FROM pending_confirmations WHERE telegram_id = %s",
        (telegram_id,),
    )
