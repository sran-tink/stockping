"""Queries against the `transactions` ledger.

One repo module per table — see CLAUDE.md's Project Layout section.

Hard constraint (CLAUDE.md): NEVER update or delete rows here — the
application only INSERTs. `current_qty` on `items` is maintained by the
`apply_stock_delta` trigger; this module never writes it directly.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from psycopg import AsyncConnection

from stockping.items import Item

# Matches the CHECK constraint on transactions.type in schema.sql.
TransactionType = str  # "use" | "restock" | "adjustment_up" | "adjustment_down" | "damage" | "missing" | "request"


@dataclass(frozen=True)
class Transaction:
    id: int
    item_id: int
    worker_id: int
    type: TransactionType
    qty: Decimal
    note: str | None
    created_at: datetime


@dataclass(frozen=True)
class TransactionResult:
    """What `insert_transaction` returns: the new ledger row's id (needed by
    /request and /report to build an alert idempotency key — data-model.md
    §2 keys damage/missing/request alerts on the transaction id) plus the
    item's post-trigger state.
    """

    transaction_id: int
    item: Item


async def insert_transaction(
    conn: AsyncConnection,
    *,
    item_id: int,
    worker_id: int,
    type: TransactionType,
    qty: Decimal,
    note: str | None,
) -> TransactionResult:
    """Insert a ledger row and return its id plus the item's post-trigger state.

    The INSERT and the trigger's UPDATE of items.current_qty are one
    statement, so they commit (or fail) together — see data-model.md §3.
    The follow-up SELECT is a separate statement (the pool is autocommit):
    it always reflects this insert, and may also reflect another write that
    committed in between, which is fine for the "Remaining: N" reply.
    """
    async with conn.cursor() as cur:
        await cur.execute(
            """
            INSERT INTO transactions (item_id, worker_id, type, qty, note)
            VALUES (%s, %s, %s, %s, %s)
            RETURNING id
            """,
            (item_id, worker_id, type, qty, note),
        )
        inserted = await cur.fetchone()
        await cur.execute(
            """
            SELECT id, code, name, unit, current_qty, reorder_threshold, is_active
            FROM items
            WHERE id = %s
            """,
            (item_id,),
        )
        row = await cur.fetchone()
    return TransactionResult(transaction_id=inserted["id"], item=Item(**row))


@dataclass(frozen=True)
class TransactionLogEntry:
    """One line of `/stock <item>`'s recent-history list — bot-spec.md §3."""

    created_at: datetime
    worker_name: str
    type: TransactionType
    qty: Decimal
    note: str | None


async def get_recent_transactions_for_item(conn: AsyncConnection, item_id: int, limit: int = 5) -> list[TransactionLogEntry]:
    async with conn.cursor() as cur:
        await cur.execute(
            """
            SELECT t.created_at, w.name AS worker_name, t.type, t.qty, t.note
            FROM transactions t
            JOIN workers w ON w.id = t.worker_id
            WHERE t.item_id = %s
            ORDER BY t.created_at DESC, t.id DESC
            LIMIT %s
            """,
            (item_id, limit),
        )
        rows = await cur.fetchall()
    return [TransactionLogEntry(**row) for row in rows]


@dataclass(frozen=True)
class TypeTotals:
    """One row of /digest's per-type totals for a time window."""

    type: TransactionType
    count: int
    qty_sum: Decimal


async def get_totals_since(conn: AsyncConnection, start: datetime, end: datetime) -> list[TypeTotals]:
    """Per-type transaction counts/qty for `/digest` — `[start, end)`, both
    tz-aware. Callers compute the window in site-local time (data-model.md
    doesn't define a "day" in UTC terms) and pass it in already resolved,
    so this module stays timezone-agnostic like the rest of the ledger.
    """
    async with conn.cursor() as cur:
        await cur.execute(
            """
            SELECT type, count(*) AS count, COALESCE(SUM(qty), 0) AS qty_sum
            FROM transactions
            WHERE created_at >= %s AND created_at < %s
            GROUP BY type
            """,
            (start, end),
        )
        rows = await cur.fetchall()
    return [TypeTotals(**row) for row in rows]
