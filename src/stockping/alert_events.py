"""Queries against the `alert_events` table.

One repo module per table — see CLAUDE.md's Project Layout section.

Idempotency (CLAUDE.md's Hard Constraints, data-model.md §2): every alert
is inserted with a UNIQUE `idempotency_key` — `damage:<transaction_id>` /
`missing:<transaction_id>` / `request:<transaction_id>` for reported
events (milestone 3), `low_stock:<item_id>:<last_sent_at>` for the
evaluator (milestone 4). `insert_alert_event` returns None on a key
collision instead of raising, so a caller that somehow runs twice for the
same logical event skips sending a second DM rather than erroring.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from psycopg import AsyncConnection

# Matches the CHECK constraint on alert_events.type in schema.sql.
AlertType = str  # "low_stock" | "damage" | "missing" | "request"


@dataclass(frozen=True)
class AlertEvent:
    id: int
    item_id: int
    type: AlertType
    idempotency_key: str
    message: str
    acknowledged_at: datetime | None
    escalation_count: int
    last_notified_at: datetime | None
    telegram_message_id: int | None
    created_at: datetime


async def insert_alert_event(
    conn: AsyncConnection,
    *,
    item_id: int,
    type: AlertType,
    idempotency_key: str,
    message: str,
) -> AlertEvent | None:
    """Claim the right to send this alert. Returns the new row, or None if
    `idempotency_key` already exists — the caller must not send a DM then.
    """
    async with conn.cursor() as cur:
        await cur.execute(
            """
            INSERT INTO alert_events (item_id, type, idempotency_key, message, last_notified_at)
            VALUES (%s, %s, %s, %s, now())
            ON CONFLICT (idempotency_key) DO NOTHING
            RETURNING id, item_id, type, idempotency_key, message, acknowledged_at,
                      escalation_count, last_notified_at, telegram_message_id, created_at
            """,
            (item_id, type, idempotency_key, message),
        )
        row = await cur.fetchone()
    return AlertEvent(**row) if row is not None else None


async def set_alert_event_message_id(conn: AsyncConnection, alert_event_id: int, telegram_message_id: int) -> None:
    """Record the PIC DM's message id once it's actually been sent.
    Informational only (and an "was it delivered?" marker: NULL means the
    send never succeeded) — acknowledgment goes by alert id, not message id.
    """
    await conn.execute(
        "UPDATE alert_events SET telegram_message_id = %s WHERE id = %s",
        (telegram_message_id, alert_event_id),
    )


_ALERT_EVENT_COLUMNS = (
    "id, item_id, type, idempotency_key, message, acknowledged_at, "
    "escalation_count, last_notified_at, telegram_message_id, created_at"
)

# bot-spec.md §4: only damage/missing reports escalate; low-stock has its
# own re-alert mechanism (item_alert_state's 4-hour cooldown) and request
# has no escalation at all.
MAX_ESCALATIONS = 3


async def get_events_due_for_escalation(conn: AsyncConnection) -> list[AlertEvent]:
    """Unacknowledged damage/missing alerts that haven't hit the 3-escalation
    cap and haven't been (re)notified in the last 30 minutes — bot-spec.md
    §4's escalation row, checked on the same evaluator tick as low-stock.
    """
    async with conn.cursor() as cur:
        await cur.execute(
            f"""
            SELECT {_ALERT_EVENT_COLUMNS}
            FROM alert_events
            WHERE type IN ('damage', 'missing')
              AND acknowledged_at IS NULL
              AND escalation_count < %s
              AND last_notified_at <= now() - interval '30 minutes'
            ORDER BY id
            """,
            (MAX_ESCALATIONS,),
        )
        rows = await cur.fetchall()
    return [AlertEvent(**row) for row in rows]


async def record_escalation(conn: AsyncConnection, alert_event_id: int, telegram_message_id: int) -> None:
    """Bump escalation_count and last_notified_at after a reminder DM was
    actually sent. Called only on a successful send — a failed send leaves
    last_notified_at untouched so the next tick retries instead of burning
    one of the 3 escalations on a DM that never arrived.
    Uses clock_timestamp(), not now() — see item_alert_state.py's
    claim_low_stock_alerts docstring for why: now() is fixed for the whole
    enclosing transaction, so a second escalation in the same transaction
    would otherwise get an identical last_notified_at.
    """
    await conn.execute(
        """
        UPDATE alert_events
        SET escalation_count = escalation_count + 1, last_notified_at = clock_timestamp(), telegram_message_id = %s
        WHERE id = %s
        """,
        (telegram_message_id, alert_event_id),
    )


async def get_unacknowledged_after_max_escalations(conn: AsyncConnection) -> list[AlertEvent]:
    """Damage/missing reports that ran out escalations without ever being
    acknowledged — bot-spec.md §4: "then logged as unacknowledged in
    digest." `/digest` surfaces these since the evaluator has given up
    resending them.
    """
    async with conn.cursor() as cur:
        await cur.execute(
            f"""
            SELECT {_ALERT_EVENT_COLUMNS}
            FROM alert_events
            WHERE type IN ('damage', 'missing')
              AND acknowledged_at IS NULL
              AND escalation_count >= %s
            ORDER BY id
            """,
            (MAX_ESCALATIONS,),
        )
        rows = await cur.fetchall()
    return [AlertEvent(**row) for row in rows]


async def acknowledge_alert_event(conn: AsyncConnection, alert_event_id: int) -> AlertEvent | None:
    """Mark this alert as acknowledged — called from the ✅ Acknowledge
    button on the alert DM and each of its reminders (bot-spec.md §4).

    Keyed on the alert's own id, not a Telegram message id: message ids are
    only unique per chat, and every reminder is a new message, so matching
    on them can't identify an alert reliably. Returns None if the alert
    doesn't exist or is already acknowledged.
    """
    async with conn.cursor() as cur:
        await cur.execute(
            f"""
            UPDATE alert_events
            SET acknowledged_at = now()
            WHERE id = %s AND acknowledged_at IS NULL
            RETURNING {_ALERT_EVENT_COLUMNS}
            """,
            (alert_event_id,),
        )
        row = await cur.fetchone()
    return AlertEvent(**row) if row is not None else None
