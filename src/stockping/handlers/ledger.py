"""`/use`, `/restock` — staging handlers that ask for Yes/No confirmation
before writing (bot-spec.md §4a: every DB-affecting command confirms).
Neither handler here writes to the ledger directly any more: each parses
its args, resolves the item (or stages an inline item picker if the query
is ambiguous — bot-spec.md §6), builds a human-readable prompt, and stages
a `pending_actions` row with a Yes/No keyboard.

`apply_use`/`apply_restock` are the functions that actually perform the
ledger write, once the worker taps Yes (or replies plain-text Y) —
called only from handlers/confirm.py's dispatch table, never directly
from these handlers, so there is exactly one write path per action type.

Parsing and reply-building are kept as pure functions (no Update/Context,
no DB) so they're testable in isolation, matching handlers/basic.py's
split between build_*/parse_* helpers and the async handlers that wire
them to Telegram and Postgres.
"""

from __future__ import annotations

import logging
from decimal import Decimal

from telegram import Update
from telegram.ext import ContextTypes

from stockping.handlers.common import (
    DB_ERROR_TEXT,
    QTY_NOT_POSITIVE_TEXT,
    build_item_not_found_reply,
    build_qty_not_numeric_reply,
    format_qty,
    parse_item_qty_note,
    parse_qty,
)
from stockping.handlers.keyboards import stage_and_send_confirm, stage_item_picker
from stockping.items import Item, resolve_item
from stockping.transactions import insert_transaction
from stockping.workers import Worker

logger = logging.getLogger(__name__)

USAGE_USE = "Usage: /use <item> <qty> [note]"
USAGE_RESTOCK = "Usage: /restock <item> <qty> [note]"
USE_CANCELLED_TEXT = "❌ Use cancelled."
RESTOCK_CANCELLED_TEXT = "❌ Restock cancelled."


# ── pure formatting helpers ───────────────────────────────────────────────


def build_use_success_reply(item: Item, qty: Decimal, new_qty: Decimal) -> str:
    return f"✅ Recorded: {format_qty(qty)} {item.unit} {item.code} used. Remaining: {format_qty(new_qty)} {item.unit}."


def build_restock_success_reply(item: Item, qty: Decimal, new_qty: Decimal) -> str:
    return (
        f"✅ Recorded: {format_qty(qty)} {item.unit} {item.code} restocked. "
        f"Now: {format_qty(new_qty)} {item.unit}."
    )


def build_use_stage_prompt(item: Item, qty: Decimal, resulting_qty: Decimal) -> str:
    if resulting_qty < 0:
        return (
            f"⚠️ Only {format_qty(item.current_qty)} left. "
            f"Use {format_qty(qty)} {item.unit} {item.code} anyway "
            f"({format_qty(item.current_qty)}→{format_qty(resulting_qty)})?"
        )
    return f"Use {format_qty(qty)} {item.unit} {item.code}, leaving {format_qty(resulting_qty)} {item.unit}?"


def build_restock_stage_prompt(item: Item, qty: Decimal, resulting_qty: Decimal) -> str:
    return f"Restock {format_qty(qty)} {item.unit} {item.code}, bringing it to {format_qty(resulting_qty)} {item.unit}?"


# ── async handlers (stage only — the ledger write happens in apply_*) ────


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
                if len(match.candidates) >= 2:
                    await stage_item_picker(
                        conn, message, telegram_id=worker.telegram_id,
                        candidates=match.candidates, resume_action_type="use",
                        resume_payload={"qty": str(qty), "note": note},
                    )
                    return
                await message.reply_text(build_item_not_found_reply(item_query, match.suggestion, "use", qty_text))
                return
            item = match.item

            resulting_qty = item.current_qty - qty
            prompt = build_use_stage_prompt(item, qty, resulting_qty)
            payload = {"item_id": item.id, "item_code": item.code, "qty": str(qty), "note": note}
            await stage_and_send_confirm(
                conn, message, telegram_id=worker.telegram_id, action_type="use", payload=payload, prompt=prompt
            )
    except Exception:
        logger.exception("use staging failed telegram_id=%s item=%s qty=%s", worker.telegram_id, item_query, qty_text)
        await message.reply_text(DB_ERROR_TEXT)
        return

    logger.info("use staged telegram_id=%s item=%s qty=%s", worker.telegram_id, item_query, qty)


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
                if len(match.candidates) >= 2:
                    await stage_item_picker(
                        conn, message, telegram_id=worker.telegram_id,
                        candidates=match.candidates, resume_action_type="restock",
                        resume_payload={"qty": str(qty), "note": note},
                    )
                    return
                await message.reply_text(
                    build_item_not_found_reply(item_query, match.suggestion, "restock", qty_text)
                )
                return
            item = match.item

            resulting_qty = item.current_qty + qty
            prompt = build_restock_stage_prompt(item, qty, resulting_qty)
            payload = {"item_id": item.id, "item_code": item.code, "qty": str(qty), "note": note}
            await stage_and_send_confirm(
                conn, message, telegram_id=worker.telegram_id, action_type="restock", payload=payload, prompt=prompt
            )
    except Exception:
        logger.exception(
            "restock staging failed telegram_id=%s item=%s qty=%s", worker.telegram_id, item_query, qty_text
        )
        await message.reply_text(DB_ERROR_TEXT)
        return

    logger.info("restock staged telegram_id=%s item=%s qty=%s", worker.telegram_id, item_query, qty)


# ── apply functions (the actual ledger write — called only from confirm.py) ──


async def apply_use(conn, *, bot, worker: Worker, payload: dict) -> str:
    item_id = payload["item_id"]
    qty = Decimal(payload["qty"])
    note = payload.get("note")

    result = await insert_transaction(conn, item_id=item_id, worker_id=worker.id, type="use", qty=qty, note=note)
    updated_item = result.item

    logger.info(
        "use telegram_id=%s item_id=%s qty=%s new_qty=%s", worker.telegram_id, item_id, qty, updated_item.current_qty
    )
    return build_use_success_reply(updated_item, qty, updated_item.current_qty)


async def apply_restock(conn, *, bot, worker: Worker, payload: dict) -> str:
    item_id = payload["item_id"]
    qty = Decimal(payload["qty"])
    note = payload.get("note")

    result = await insert_transaction(conn, item_id=item_id, worker_id=worker.id, type="restock", qty=qty, note=note)
    updated_item = result.item

    logger.info(
        "restock telegram_id=%s item_id=%s qty=%s new_qty=%s",
        worker.telegram_id, item_id, qty, updated_item.current_qty,
    )
    return build_restock_success_reply(updated_item, qty, updated_item.current_qty)
