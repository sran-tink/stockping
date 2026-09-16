"""Queries against `item_alert_state` — the evaluator's arm/cooldown state
for low-stock alerts. One repo module per table — see CLAUDE.md's Project
Layout section.

See docs/data-model.md's `item_alert_state` section for the full rationale:
one alert per low-stock *episode* (armed -> false on alert), re-armed once
stock recovers above threshold, plus a 4-hour re-alert while it stays low.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from psycopg import AsyncConnection


@dataclass(frozen=True)
class LowStockClaim:
    item_id: int
    last_sent_at: datetime
    code: str
    unit: str
    current_qty: Decimal
    # Never None here even though items.reorder_threshold is nullable: the
    # claim query below only returns rows where `current_qty <=
    # reorder_threshold` held true, and that comparison is NULL-safe (false)
    # for a NULL threshold — a "no alert" item can never be claimed.
    reorder_threshold: Decimal


async def ensure_alert_state_rows(conn: AsyncConnection) -> None:
    """Create a missing `item_alert_state` row for every active item.

    data-model.md §2 says a row is created "at /additem time (or lazily...
    before the claim)" — /additem doesn't exist until milestone 5, so the
    evaluator ensures the row itself each tick before claiming.
    """
    await conn.execute(
        """
        INSERT INTO item_alert_state (item_id, alert_type)
        SELECT id, 'low_stock' FROM items WHERE is_active
        ON CONFLICT (item_id, alert_type) DO NOTHING
        """
    )


async def rearm_recovered_items(conn: AsyncConnection) -> None:
    """Re-arm anything that recovered above threshold — data-model.md §2's
    claim-query step 1, run before the claim itself each tick."""
    await conn.execute(
        """
        UPDATE item_alert_state s SET is_armed = true
        FROM items i
        WHERE s.item_id = i.id AND s.alert_type = 'low_stock'
          AND NOT s.is_armed AND i.current_qty > i.reorder_threshold
        """
    )


async def claim_low_stock_alerts(conn: AsyncConnection) -> list[LowStockClaim]:
    """Atomically claim the right to alert for every item at/under threshold
    that's either newly armed or due for its 4-hour re-alert.

    data-model.md §2's claim query, step 2: a single atomic UPDATE, so two
    evaluator ticks (or two processes) can never both claim the same
    low-stock episode. A returned row means "you send it."

    Uses clock_timestamp(), not now(): now() is fixed for the lifetime of
    the enclosing transaction, so two claims inside one transaction (as
    tests run each in a single wrapping transaction — see conftest.py)
    would get an identical last_sent_at and therefore an identical
    idempotency key, silently colliding on the second claim's INSERT.
    clock_timestamp() always reflects actual statement-execution time.
    """
    async with conn.cursor() as cur:
        await cur.execute(
            """
            UPDATE item_alert_state s SET is_armed = false, last_sent_at = clock_timestamp()
            FROM items i
            WHERE s.item_id = i.id AND s.alert_type = 'low_stock'
              AND i.is_active AND i.current_qty <= i.reorder_threshold
              AND (s.is_armed OR s.last_sent_at < now() - interval '4 hours')
            RETURNING s.item_id, s.last_sent_at, i.code, i.unit, i.current_qty, i.reorder_threshold
            """
        )
        rows = await cur.fetchall()
    return [LowStockClaim(**row) for row in rows]
