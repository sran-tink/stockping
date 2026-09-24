"""`/request` and `/report` — staging handlers that ask for Yes/No
confirmation before writing (bot-spec.md §2, §4, §4a).

Neither handler writes to the ledger or notifies the PIC directly any
more: each parses its args, resolves the item (or stages an inline item
picker if ambiguous), builds a human-readable prompt, and stages a
`pending_actions` row. `apply_request`/`apply_report` do the ledger write
AND the immediate PIC DM once the worker actually confirms — called only
from handlers/confirm.py's dispatch table. Moving the PIC notification to
apply time (instead of firing it the moment the command was typed) means
the PIC is notified only once the worker has confirmed, not on a report
the worker goes on to cancel.
"""

from __future__ import annotations

import logging
from decimal import Decimal

from telegram.error import TelegramError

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
from stockping.handlers.keyboards import build_ack_keyboard, stage_and_send_confirm, stage_item_picker
from stockping.items import Item, resolve_item
from stockping.transactions import insert_transaction
from stockping.workers import Worker, get_active_pic

logger = logging.getLogger(__name__)

USAGE_REQUEST = "Usage: /request <item> <qty> [note]"
USAGE_REPORT = "Usage: /report <damaged|missing> <item> <qty> [note]"
REQUEST_CANCELLED_TEXT = "❌ Request cancelled."
REPORT_CANCELLED_TEXT = "❌ Report cancelled."

# bot-spec.md §2's /report keyword -> transactions.type (schema.sql's CHECK
# constraint spells the type "damage", but the command word is "damaged").
_REPORT_KIND_TO_TYPE = {"damaged": "damage", "damage": "damage", "missing": "missing"}
_TYPE_TO_VERB = {"damage": "damaged", "missing": "missing"}
_TYPE_TO_LABEL = {"damage": "DAMAGED", "missing": "MISSING"}
_ACKNOWLEDGEABLE_TYPES = {"damage", "missing"}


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


def build_request_stage_prompt(item: Item, qty: Decimal) -> str:
    return f"Request {item_label(item, qty)} from the PIC?"


def build_request_pic_message(worker_name: str, item: Item, qty: Decimal, note: str | None) -> str:
    base = f"📨 Request from {worker_name}: {item_label(item, qty)}."
    if note:
        base += f' "{note}"'
    return base


def build_report_worker_reply(item: Item, qty: Decimal, type_: str) -> str:
    verb = _TYPE_TO_VERB[type_]
    return f"🛠️ Recorded: {format_qty(qty)} {item.unit} {item.code} {verb}. PIC notified."


def build_report_stage_prompt(item: Item, qty: Decimal, type_: str) -> str:
    verb = _TYPE_TO_VERB[type_]
    return f"Report {format_qty(qty)} {item.unit} {item.code} {verb}? The PIC will be notified."


def build_report_pic_message(type_: str, item: Item, qty: Decimal, worker_name: str, note: str | None) -> str:
    label = _TYPE_TO_LABEL[type_]
    base = f"⚠️ {label} — {item.code} x{format_qty(qty)}, reported by {worker_name}"
    if note:
        base += f': "{note}"'
    return base


# ── PIC notification (shared by apply_request/apply_report) ─────────────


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

        # Only damage/missing escalate until acknowledged (bot-spec.md §4),
        # so only they carry an Acknowledge button; a request is FYI.
        reply_markup = build_ack_keyboard(event.id) if type_ in _ACKNOWLEDGEABLE_TYPES else None
        sent = await bot.send_message(chat_id=pic.telegram_id, text=message_text, reply_markup=reply_markup)
        await set_alert_event_message_id(conn, event.id, sent.message_id)
    except TelegramError:
        logger.warning(
            "PIC DM failed (e.g. PIC hasn't pressed /start) pic_telegram_id=%s idempotency_key=%s",
            pic.telegram_id, idempotency_key, exc_info=True,
        )
    except Exception:
        logger.exception("notify_pic failed idempotency_key=%s", idempotency_key)


# ── async handlers (stage only — write + notify happen in apply_*) ──────


async def request_command(update, context) -> None:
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
                if len(match.candidates) >= 2:
                    await stage_item_picker(
                        conn, message, telegram_id=worker.telegram_id,
                        candidates=match.candidates, resume_action_type="request",
                        resume_payload={"qty": str(qty), "note": note},
                    )
                    return
                await message.reply_text(build_item_not_found_reply(item_query, match.suggestion, "request", qty_text))
                return
            item = match.item

            prompt = build_request_stage_prompt(item, qty)
            payload = {"item_id": item.id, "item_code": item.code, "qty": str(qty), "note": note}
            await stage_and_send_confirm(
                conn, message, telegram_id=worker.telegram_id, action_type="request", payload=payload, prompt=prompt
            )
    except Exception:
        logger.exception(
            "request staging failed telegram_id=%s item=%s qty=%s", worker.telegram_id, item_query, qty_text
        )
        await message.reply_text(DB_ERROR_TEXT)
        return

    logger.info("request staged telegram_id=%s item=%s qty=%s", worker.telegram_id, item_query, qty)


async def report_command(update, context) -> None:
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
                if len(match.candidates) >= 2:
                    await stage_item_picker(
                        conn, message, telegram_id=worker.telegram_id,
                        candidates=match.candidates, resume_action_type="report",
                        resume_payload={"type": type_, "qty": str(qty), "note": note},
                    )
                    return
                await message.reply_text(build_item_not_found_reply(item_query, match.suggestion, "report", qty_text))
                return
            item = match.item

            prompt = build_report_stage_prompt(item, qty, type_)
            payload = {"item_id": item.id, "item_code": item.code, "type": type_, "qty": str(qty), "note": note}
            await stage_and_send_confirm(
                conn, message, telegram_id=worker.telegram_id, action_type="report", payload=payload, prompt=prompt
            )
    except Exception:
        logger.exception(
            "report staging failed telegram_id=%s kind=%s item=%s qty=%s",
            worker.telegram_id, kind_text, item_query, qty_text,
        )
        await message.reply_text(DB_ERROR_TEXT)
        return

    logger.info("report staged telegram_id=%s type=%s item=%s qty=%s", worker.telegram_id, type_, item_query, qty)


# ── apply functions (write + notify — called only from confirm.py) ──────


async def apply_request(conn, *, bot, worker: Worker, payload: dict) -> str:
    item_id = payload["item_id"]
    item_code = payload["item_code"]
    qty = Decimal(payload["qty"])
    note = payload.get("note")

    result = await insert_transaction(conn, item_id=item_id, worker_id=worker.id, type="request", qty=qty, note=note)
    item = result.item
    pic_message = build_request_pic_message(worker.name, item, qty, note)
    await _notify_pic(
        bot, conn, item_id=item_id, type_="request", transaction_id=result.transaction_id, message_text=pic_message
    )

    logger.info("request telegram_id=%s item=%s qty=%s", worker.telegram_id, item_code, qty)
    return build_request_worker_reply(item, qty)


async def apply_report(conn, *, bot, worker: Worker, payload: dict) -> str:
    item_id = payload["item_id"]
    item_code = payload["item_code"]
    type_ = payload["type"]
    qty = Decimal(payload["qty"])
    note = payload.get("note")

    result = await insert_transaction(conn, item_id=item_id, worker_id=worker.id, type=type_, qty=qty, note=note)
    item = result.item
    pic_message = build_report_pic_message(type_, item, qty, worker.name, note)
    await _notify_pic(
        bot, conn, item_id=item_id, type_=type_, transaction_id=result.transaction_id, message_text=pic_message
    )

    logger.info("report telegram_id=%s type=%s item=%s qty=%s", worker.telegram_id, type_, item_code, qty)
    return build_report_worker_reply(item, qty, type_)
