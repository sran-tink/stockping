"""`/use`, `/restock`, and the plain-text Y/N reply that confirms a `/use`
that would take stock negative.

Parsing and reply-building are kept as pure functions (no Update/Context,
no DB) so they're testable in isolation, matching handlers/basic.py's
split between build_*/parse_* helpers and the async handlers that wire
them to Telegram and Postgres.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from decimal import Decimal, InvalidOperation

from telegram import Update
from telegram.ext import ContextTypes

from stockping.items import Item, resolve_item
from stockping.pending_confirmations import (
    delete_pending_confirmation,
    get_pending_confirmation,
    upsert_pending_confirmation,
)
from stockping.transactions import insert_transaction
from stockping.workers import Worker

logger = logging.getLogger(__name__)

USAGE_USE = "Usage: /use <item> <qty> [note]"
USAGE_RESTOCK = "Usage: /restock <item> <qty> [note]"
QTY_NOT_POSITIVE_TEXT = "Qty must be greater than 0."
USE_CANCELLED_TEXT = "❌ Use cancelled."
DB_ERROR_TEXT = "⚠️ Couldn't record that — please try again in a moment."

# bot-spec.md §7: only a bare Y or N (case-insensitive) is the confirmation
# path — anything else falls through to "ignore".
_CONFIRM_YES = "Y"
_CONFIRM_NO = "N"


# ── pure parsing/formatting helpers ─────────────────────────────────────


def parse_item_qty_note(args: Sequence[str]) -> tuple[str, str, str | None] | None:
    """Split `<item> <qty> [note...]` args. None if item or qty is missing."""
    if len(args) < 2:
        return None
    item_query, qty_text, *rest = args
    note = " ".join(rest) if rest else None
    return item_query, qty_text, note


def parse_qty(text: str) -> Decimal | None:
    """A positive-or-not Decimal, or None if `text` isn't a plain finite number.

    Decimal("nan")/Decimal("inf") parse without raising, so finiteness is
    checked explicitly — those aren't valid quantities either.
    """
    try:
        value = Decimal(text)
    except InvalidOperation:
        return None
    return value if value.is_finite() else None


def format_qty(value: Decimal) -> str:
    """Whole numbers print bare ('8'), fractional ones keep their digits ('8.5')."""
    integral = value.to_integral_value()
    if value == integral:
        return str(integral)
    return str(value.normalize())


def build_qty_not_numeric_reply(command: str) -> str:
    return f"Qty must be a number: /{command} <item> <qty> [note]"


def build_item_not_found_reply(query: str, suggestion: str | None, command: str, qty_text: str) -> str:
    if suggestion:
        return f"❓ No item '{query}'. Did you mean {suggestion}? Reply /{command} {suggestion} {qty_text}"
    return f"❓ No item '{query}'."


def build_use_success_reply(item: Item, qty: Decimal, new_qty: Decimal) -> str:
    return f"✅ Recorded: {format_qty(qty)} {item.unit} {item.code} used. Remaining: {format_qty(new_qty)} {item.unit}."


def build_restock_success_reply(item: Item, qty: Decimal, new_qty: Decimal) -> str:
    return (
        f"✅ Recorded: {format_qty(qty)} {item.unit} {item.code} restocked. "
        f"Now: {format_qty(new_qty)} {item.unit}."
    )


def build_use_confirm_prompt(item: Item, resulting_qty: Decimal) -> str:
    return (
        f"⚠️ Only {format_qty(item.current_qty)} left. "
        f"Recorded anyway ({format_qty(item.current_qty)}→{format_qty(resulting_qty)})? Reply Y to confirm."
    )


# ── async handlers ───────────────────────────────────────────────────────


async def use_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    worker: Worker = context.user_data["worker"]
    message = update.effective_message

    parsed = parse_item_qty_note(context.args)
    if parsed is None:
        await message.reply_text(USAGE_USE)
        return
    item_query, qty_text, note = parsed

    qty = parse_qty(qty_text)
    if qty is None:
        await message.reply_text(build_qty_not_numeric_reply("use"))
        return
    if qty <= 0:
        await message.reply_text(QTY_NOT_POSITIVE_TEXT)
        return

    pool = context.bot_data["pool"]
    try:
        async with pool.connection() as conn:
            match = await resolve_item(conn, item_query)
            if match.item is None:
                await message.reply_text(build_item_not_found_reply(item_query, match.suggestion, "use", qty_text))
                return
            item = match.item

            resulting_qty = item.current_qty - qty
            if resulting_qty < 0:
                await upsert_pending_confirmation(
                    conn, telegram_id=worker.telegram_id, item_id=item.id, qty=qty, note=note
                )
                logger.info(
                    "use pending-confirm telegram_id=%s item=%s qty=%s resulting_qty=%s",
                    worker.telegram_id, item.code, qty, resulting_qty,
                )
                await message.reply_text(build_use_confirm_prompt(item, resulting_qty))
                return

            updated_item = await insert_transaction(
                conn, item_id=item.id, worker_id=worker.id, type="use", qty=qty, note=note
            )
    except Exception:
        logger.exception("use failed telegram_id=%s item=%s qty=%s", worker.telegram_id, item_query, qty_text)
        await message.reply_text(DB_ERROR_TEXT)
        return

    logger.info(
        "use telegram_id=%s item=%s qty=%s new_qty=%s", worker.telegram_id, item.code, qty, updated_item.current_qty
    )
    await message.reply_text(build_use_success_reply(item, qty, updated_item.current_qty))


async def restock_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    worker: Worker = context.user_data["worker"]
    message = update.effective_message

    parsed = parse_item_qty_note(context.args)
    if parsed is None:
        await message.reply_text(USAGE_RESTOCK)
        return
    item_query, qty_text, note = parsed

    qty = parse_qty(qty_text)
    if qty is None:
        await message.reply_text(build_qty_not_numeric_reply("restock"))
        return
    if qty <= 0:
        await message.reply_text(QTY_NOT_POSITIVE_TEXT)
        return

    pool = context.bot_data["pool"]
    try:
        async with pool.connection() as conn:
            match = await resolve_item(conn, item_query)
            if match.item is None:
                await message.reply_text(
                    build_item_not_found_reply(item_query, match.suggestion, "restock", qty_text)
                )
                return
            item = match.item

            updated_item = await insert_transaction(
                conn, item_id=item.id, worker_id=worker.id, type="restock", qty=qty, note=note
            )
    except Exception:
        logger.exception("restock failed telegram_id=%s item=%s qty=%s", worker.telegram_id, item_query, qty_text)
        await message.reply_text(DB_ERROR_TEXT)
        return

    logger.info(
        "restock telegram_id=%s item=%s qty=%s new_qty=%s",
        worker.telegram_id, item.code, qty, updated_item.current_qty,
    )
    await message.reply_text(build_restock_success_reply(item, qty, updated_item.current_qty))


async def confirmation_reply(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Plain-text Y/N handler for the /use-exceeds-stock confirm flow.

    bot-spec.md §7's precedence list has this as branch (2) — "sender has a
    pending_confirmations row under ~2 min old and the text is Y/N" — with
    branch (1) (alert-DM acknowledgment) landing in milestone 4. Anything
    that doesn't match here is branch (3): ignore, do nothing.
    """
    message = update.effective_message
    if message is None or not message.text:
        return
    text = message.text.strip().upper()
    if text not in (_CONFIRM_YES, _CONFIRM_NO):
        return

    worker: Worker | None = context.user_data.get("worker")
    if worker is None:
        return

    pool = context.bot_data["pool"]
    try:
        async with pool.connection() as conn:
            pending = await get_pending_confirmation(conn, worker.telegram_id)
            if pending is None:
                return
            await delete_pending_confirmation(conn, worker.telegram_id)

            if text == _CONFIRM_NO:
                await message.reply_text(USE_CANCELLED_TEXT)
                return

            updated_item = await insert_transaction(
                conn, item_id=pending.item_id, worker_id=worker.id, type="use", qty=pending.qty, note=pending.note
            )
    except Exception:
        logger.exception("use-confirm failed telegram_id=%s", worker.telegram_id)
        await message.reply_text(DB_ERROR_TEXT)
        return

    logger.info(
        "use-confirmed telegram_id=%s item=%s qty=%s new_qty=%s",
        worker.telegram_id, updated_item.code, pending.qty, updated_item.current_qty,
    )
    await message.reply_text(build_use_success_reply(updated_item, pending.qty, updated_item.current_qty))
