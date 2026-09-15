"""Queries against `pending_actions` — generalized scratch state for
"stage a DB-affecting action, confirm via Yes/No before writing"
(docs/bot-spec.md §4a). Replaces the single-purpose pending_confirmations
module (which only ever staged a `/use` overshoot): every DB-affecting
command now stages a row here — item_id, qty, whatever else the action
needs, plus a human-readable prompt — and waits for a Yes/No before any
handler in handlers/ writes to the ledger or another table.

Not part of the ledger — never referenced by transactions. One row per
sender; a new pending action from the same sender overwrites the old one.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from psycopg import AsyncConnection
from psycopg.types.json import Jsonb

# Rows older than this are treated as expired — same ~2 min rule the old
# pending_confirmations table used.
CONFIRMATION_TTL = "2 minutes"

_COLUMNS = "telegram_id, action_type, payload, prompt, prompt_message_id, created_at"


@dataclass(frozen=True)
class PendingAction:
    telegram_id: int
    action_type: str
    payload: dict
    prompt: str
    prompt_message_id: int | None
    created_at: datetime


async def upsert_pending_action(
    conn: AsyncConnection,
    *,
    telegram_id: int,
    action_type: str,
    payload: dict,
    prompt: str,
    prompt_message_id: int | None = None,
) -> None:
    await conn.execute(
        """
        INSERT INTO pending_actions (telegram_id, action_type, payload, prompt, prompt_message_id, created_at)
        VALUES (%s, %s, %s, %s, %s, now())
        ON CONFLICT (telegram_id) DO UPDATE SET
            action_type = excluded.action_type,
            payload = excluded.payload,
            prompt = excluded.prompt,
            prompt_message_id = excluded.prompt_message_id,
            created_at = excluded.created_at
        """,
        (telegram_id, action_type, Jsonb(payload), prompt, prompt_message_id),
    )


async def set_pending_action_message_id(conn: AsyncConnection, telegram_id: int, message_id: int) -> None:
    """Stamped right after the prompt is actually sent — mirrors
    alert_events.py's set_alert_event_message_id: the row is upserted
    first (before Telegram has returned a message id), then stamped once
    it has."""
    await conn.execute(
        "UPDATE pending_actions SET prompt_message_id = %s WHERE telegram_id = %s",
        (message_id, telegram_id),
    )


async def get_pending_action(conn: AsyncConnection, telegram_id: int) -> PendingAction | None:
    """The sender's pending action, or None if there isn't one or it
    expired. Non-destructive — used only where a peek-before-rewrite is
    needed (the item-picker's pick-then-re-stage step); every other caller
    should use claim_pending_action instead."""
    async with conn.cursor() as cur:
        await cur.execute(
            f"""
            SELECT {_COLUMNS}
            FROM pending_actions
            WHERE telegram_id = %s AND created_at > now() - interval '{CONFIRMATION_TTL}'
            """,
            (telegram_id,),
        )
        row = await cur.fetchone()
    return PendingAction(**row) if row is not None else None


async def claim_pending_action(
    conn: AsyncConnection, telegram_id: int, *, prompt_message_id: int | None = None
) -> PendingAction | None:
    """Atomically remove and return the sender's pending action, or None if
    there isn't one, it expired, or (when prompt_message_id is given) it
    doesn't match the tapped message.

    A single DELETE ... RETURNING, not a SELECT followed by a DELETE:
    Telegram can and does redeliver a callback_query on retry, and two
    concurrent handler invocations doing SELECT-then-DELETE could both see
    the row and both apply it — e.g. a double ledger insert. This is the
    same atomic-claim idiom item_alert_state.py's low-stock claim already
    uses (docs/data-model.md §2): the second caller's claim simply returns
    nothing.

    prompt_message_id is passed on the button-tap confirm path (must match
    the message the tapped buttons live on, so a stale button under an
    older, already-superseded message can't apply a newer staged action)
    and omitted on the plain-text Y/N fallback path, which has no message
    id to match against.
    """
    async with conn.cursor() as cur:
        if prompt_message_id is not None:
            await cur.execute(
                f"""
                DELETE FROM pending_actions
                WHERE telegram_id = %s
                  AND created_at > now() - interval '{CONFIRMATION_TTL}'
                  AND prompt_message_id = %s
                RETURNING {_COLUMNS}
                """,
                (telegram_id, prompt_message_id),
            )
        else:
            await cur.execute(
                f"""
                DELETE FROM pending_actions
                WHERE telegram_id = %s AND created_at > now() - interval '{CONFIRMATION_TTL}'
                RETURNING {_COLUMNS}
                """,
                (telegram_id,),
            )
        row = await cur.fetchone()
    return PendingAction(**row) if row is not None else None
