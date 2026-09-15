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
TransactionType = str  # "use" | "restock" | "adjustment" | "damage" | "missing" | "request"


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

    The INSERT and the trigger's UPDATE of items.current_qty run inside
    the same statement's transaction, so the follow-up SELECT below always
    sees this transaction's own effect applied — see data-model.md §3.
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
