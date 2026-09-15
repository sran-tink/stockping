"""`/request` and `/report` — immediate PIC notifications (bot-spec.md §2,
§4). Unlike low-stock (milestone 4's evaluator), these notify in the
handler itself: no cooldown, no evaluator involvement, one DM per event.

Parsing/formatting are kept as pure functions, no Update/Context/DB —
same split as handlers/ledger.py and handlers/common.py.
"""

from __future__ import annotations

import logging
from decimal import Decimal

from telegram import Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from stockping.alert_events import insert_alert_event, set_alert_event_message_id
from stockping.handlers.common import (
    DB_ERROR_TEXT,
    QTY_NOT_POSITIVE_TEXT,
    build_item_not_found_reply,
    build_qty_not_numeric_reply,
    format_qty,
    item_label,
    parse_qty,
)
from stockping.items import Item, resolve_item
from stockping.transactions import insert_transaction
from stockping.workers import Worker, get_active_pic

logger = logging.getLogger(__name__)

USAGE_REQUEST = "Usage: /request <item> <qty> [note]"
USAGE_REPORT = "Usage: /report <damaged|missing> <item> <qty> [note]"

# bot-spec.md §2's /report keyword -> transactions.type (schema.sql's CHECK
# constraint spells the type "damage", but the command word is "damaged").
_REPORT_KIND_TO_TYPE = {"damaged": "damage", "damage": "damage", "missing": "missing"}
_TYPE_TO_VERB = {"damage": "damaged", "missing": "missing"}
_TYPE_TO_LABEL = {"damage": "DAMAGED", "missing": "MISSING"}


# ── pure parsing/formatting helpers ─────────────────────────────────────


def parse_report_args(args) -> tuple[str, str, str, str | None] | None:
    """Split `<kind> <item> <qty> [note...]` args. None if any of the first
    three positional args is missing."""
    if len(args) < 3:
        return None
    kind_text, item_query, qty_text, *rest = args
    note = " ".join(rest) if rest else None
    return kind_text, item_query, qty_text, note


def parse_report_kind(text: str) -> str | None:
    """'damaged'/'damage' -> 'damage', 'missing' -> 'missing'; else None."""
    return _REPORT_KIND_TO_TYPE.get(text.strip().lower())


def build_request_worker_reply(item: Item, qty: Decimal) -> str:
    return f"📨 Request sent to PIC: {item_label(item, qty)}."


def build_request_pic_message(worker_name: str, item: Item, qty: Decimal, note: str | None) -> str:
    base = f"📨 Request from {worker_name}: {item_label(item, qty)}."
    if note:
        base += f' "{note}"'
    return base


def build_report_worker_reply(item: Item, qty: Decimal, type_: str) -> str:
    verb = _TYPE_TO_VERB[type_]
    return f"🛠️ Recorded: {format_qty(qty)} {item.unit} {item.code} {verb}. PIC notified."


def build_report_pic_message(type_: str, item: Item, qty: Decimal, worker_name: str, note: str | None) -> str:
    label = _TYPE_TO_LABEL[type_]
    base = f"⚠️ {label} — {item.code} x{format_qty(qty)}, reported by {worker_name}"
    if note:
        base += f': "{note}"'
    return base


# ── PIC notification (shared by /request and /report) ───────────────────


async def _notify_pic(bot, conn, *, item_id: int, type_: str, transaction_id: int, message_text: str) -> None:
    """Best-effort: the ledger row is already committed by the time this
    runs, so a notification failure here must not surface as a DB error to
    the reporting worker — it's logged instead. See KIV.md #2 (settled):
    Telegram can't DM a PIC who never pressed /start, and that 403 must
    not take the handler down with it.
    """
    pic = await get_active_pic(conn)
    if pic is None:
        logger.warning("no active PIC registered — skipping notify type=%s item_id=%s", type_, item_id)
        return

    idempotency_key = f"{type_}:{transaction_id}"
    try:
        event = await insert_alert_event(
            conn, item_id=item_id, type=type_, idempotency_key=idempotency_key, message=message_text
        )
        if event is None:
            logger.info("alert already recorded — skipping duplicate DM idempotency_key=%s", idempotency_key)
            return

        sent = await bot.send_message(chat_id=pic.telegram_id, text=message_text)
        await set_alert_event_message_id(conn, event.id, sent.message_id)
    except TelegramError:
        logger.warning(
            "PIC DM failed (e.g. PIC hasn't pressed /start) pic_telegram_id=%s idempotency_key=%s",
            pic.telegram_id, idempotency_key, exc_info=True,
        )
    except Exception:
        logger.exception("notify_pic failed idempotency_key=%s", idempotency_key)


# ── async handlers ───────────────────────────────────────────────────────


async def request_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    worker: Worker = context.user_data["worker"]
    message = update.effective_message

    args = context.args
    if len(args) < 2:
        await message.reply_text(USAGE_REQUEST)
        return
    item_query, qty_text, *rest = args
    note = " ".join(rest) if rest else None

    qty = parse_qty(qty_text)
    if qty is None:
        await message.reply_text(build_qty_not_numeric_reply("request"))
        return
    if qty <= 0:
        await message.reply_text(QTY_NOT_POSITIVE_TEXT)
        return

    pool = context.bot_data["pool"]
    try:
        async with pool.connection() as conn:
            match = await resolve_item(conn, item_query)
            if match.item is None:
                await message.reply_text(build_item_not_found_reply(item_query, match.suggestion, "request", qty_text))
                return
            item = match.item

            result = await insert_transaction(
                conn, item_id=item.id, worker_id=worker.id, type="request", qty=qty, note=note
            )
            pic_message = build_request_pic_message(worker.name, item, qty, note)
            await _notify_pic(
                context.bot, conn,
                item_id=item.id, type_="request", transaction_id=result.transaction_id, message_text=pic_message,
            )
    except Exception:
        logger.exception("request failed telegram_id=%s item=%s qty=%s", worker.telegram_id, item_query, qty_text)
        await message.reply_text(DB_ERROR_TEXT)
        return

    logger.info("request telegram_id=%s item=%s qty=%s", worker.telegram_id, item.code, qty)
    await message.reply_text(build_request_worker_reply(item, qty))


async def report_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    worker: Worker = context.user_data["worker"]
    message = update.effective_message

    parsed = parse_report_args(context.args)
    if parsed is None:
        await message.reply_text(USAGE_REPORT)
        return
    kind_text, item_query, qty_text, note = parsed

    type_ = parse_report_kind(kind_text)
    if type_ is None:
        await message.reply_text(USAGE_REPORT)
        return

    qty = parse_qty(qty_text)
    if qty is None:
        await message.reply_text(build_qty_not_numeric_reply("report"))
        return
    if qty <= 0:
        await message.reply_text(QTY_NOT_POSITIVE_TEXT)
        return

    pool = context.bot_data["pool"]
    try:
        async with pool.connection() as conn:
            match = await resolve_item(conn, item_query)
            if match.item is None:
                await message.reply_text(build_item_not_found_reply(item_query, match.suggestion, "report", qty_text))
                return
            item = match.item

            result = await insert_transaction(
                conn, item_id=item.id, worker_id=worker.id, type=type_, qty=qty, note=note
            )
            pic_message = build_report_pic_message(type_, item, qty, worker.name, note)
            await _notify_pic(
                context.bot, conn,
                item_id=item.id, type_=type_, transaction_id=result.transaction_id, message_text=pic_message,
            )
    except Exception:
        logger.exception(
            "report failed telegram_id=%s kind=%s item=%s qty=%s", worker.telegram_id, kind_text, item_query, qty_text
        )
        await message.reply_text(DB_ERROR_TEXT)
        return

    logger.info("report telegram_id=%s type=%s item=%s qty=%s", worker.telegram_id, type_, item.code, qty)
    await message.reply_text(build_report_worker_reply(item, qty, type_))
