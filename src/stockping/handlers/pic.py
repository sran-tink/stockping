"""PIC-only commands: `/low`, `/stock`, `/digest`, `/additem`,
`/setthreshold`, `/adduser`, `/count` — bot-spec.md §3, plus `/adduser` and
`/count` from KIV.md's now-settled items (both needed a PIC command to
hang off, which didn't exist before this milestone).

Every handler here starts with the same role check — bot-spec.md §5's
"This command is for the PIC only." reply — since registration_gate only
verifies the sender is *a* registered worker, not that they're the PIC.

Parsing/formatting are kept as pure functions, no Update/Context/DB — same
split as handlers/ledger.py and handlers/reports.py. build_digest_message
and digest_window_for are also used by stockping.evaluator for the daily
digest push (KIV.md's now-settled "/digest is pull-only" item, option b).
"""

from __future__ import annotations

import logging
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from telegram import Update
from telegram.ext import ContextTypes

from stockping.alert_events import AlertEvent, get_unacknowledged_after_max_escalations
from stockping.handlers.common import (
    DB_ERROR_TEXT,
    PIC_ONLY_TEXT,
    build_item_not_found_reply,
    format_qty,
    parse_qty,
)
from stockping.items import Item, get_low_stock_items, insert_item, item_code_exists, resolve_item, update_item_threshold
from stockping.transactions import (
    TransactionLogEntry,
    TypeTotals,
    get_recent_transactions_for_item,
    get_totals_since,
    insert_transaction,
)
from stockping.workers import Worker, get_active_pic, insert_worker, telegram_id_exists

logger = logging.getLogger(__name__)

USAGE_STOCK = "Usage: /stock <item>"
USAGE_ADDITEM = "Usage: /additem <code> <unit> <threshold> <name...>"
USAGE_SETTHRESHOLD = "Usage: /setthreshold <item> <qty>"
USAGE_ADDUSER = "Usage: /adduser <telegram_id> <name> <role>"
USAGE_COUNT = "Usage: /count <item> <actual_qty>"
THRESHOLD_NOT_VALID_TEXT = "Threshold must be a number ≥ 0."
COUNT_QTY_NOT_VALID_TEXT = "Count must be a number ≥ 0."
ITEM_CODE_HAS_SPACES_TEXT = "Item code can't contain spaces."

_VALID_ROLES = {"worker", "pic"}

# KIV.md's now-settled "adjustment can only increase stock" item: the type
# is split so qty stays always-positive (CLAUDE.md's Hard Constraints)
# while still allowing a physical count to correct stock downward.
_UP = "adjustment_up"
_DOWN = "adjustment_down"

# bot-spec.md §3's /digest: today's totals grouped by type, in a fixed
# reading order (usage first, then supply, then problems).
_DIGEST_TYPE_ORDER = ["use", "restock", "request", "damage", "missing", _UP, _DOWN]
_DIGEST_TYPE_LABELS = {
    "use": "Uses",
    "restock": "Restocks",
    "request": "Requests",
    "damage": "Damage",
    "missing": "Missing",
    _UP: "Adjustments (up)",
    _DOWN: "Adjustments (down)",
}


# ── pure parsing helpers ─────────────────────────────────────────────────


def parse_additem_args(args) -> tuple[str, str, str, str] | None:
    """`<code> <unit> <threshold> <name...>` — name comes last because it's
    the only field that can contain spaces (bot-spec.md §3)."""
    if len(args) < 4:
        return None
    code, unit, threshold_text, *name_parts = args
    return code, unit, threshold_text, " ".join(name_parts)


def parse_setthreshold_args(args) -> tuple[str, str] | None:
    if len(args) < 2:
        return None
    return args[0], args[1]


def parse_count_args(args) -> tuple[str, str] | None:
    """`<item> <actual_qty>` — KIV.md's now-settled adjustment item: the PIC
    reports what they physically counted, not a difference, since asking
    for a difference is more error-prone."""
    if len(args) < 2:
        return None
    return args[0], args[1]


def parse_adduser_args(args) -> tuple[str, str, str] | None:
    """`<telegram_id> <name...> <role>` — name is sandwiched between two
    single-token fields since it's the only one that can contain spaces."""
    if len(args) < 3:
        return None
    telegram_id_text = args[0]
    role_text = args[-1]
    name = " ".join(args[1:-1])
    if not name:
        return None
    return telegram_id_text, name, role_text


def digest_window_for(site_tz: ZoneInfo, now: datetime | None = None) -> tuple[datetime, datetime, date]:
    """[start, end) for "today" in site-local time, plus that local date —
    shared by digest_command (pull) and the evaluator's daily push."""
    now_local = (now or datetime.now(site_tz)).astimezone(site_tz)
    start_local = datetime.combine(now_local.date(), time.min, tzinfo=site_tz)
    return start_local, start_local + timedelta(days=1), now_local.date()


# ── pure reply builders ──────────────────────────────────────────────────


def build_low_stock_reply(items: list[Item]) -> str:
    if not items:
        return "✅ No items at or below threshold."
    lines = [f"📉 Low stock ({len(items)}):"]
    lines += [
        f"{item.code} — {format_qty(item.current_qty)} {item.unit} (threshold {format_qty(item.reorder_threshold)})"
        for item in items
    ]
    return "\n".join(lines)


def build_stock_reply(item: Item, entries: list[TransactionLogEntry], site_tz: ZoneInfo) -> str:
    lines = [f"{item.code}: {format_qty(item.current_qty)} {item.unit} (threshold {format_qty(item.reorder_threshold)})"]
    if not entries:
        lines.append("No transactions yet.")
        return "\n".join(lines)

    lines.append(f"Last {len(entries)}:")
    for entry in entries:
        local = entry.created_at.astimezone(site_tz)
        sign = "+" if entry.type in ("restock", _UP) else ("" if entry.type == "request" else "-")
        note_suffix = f' "{entry.note}"' if entry.note else ""
        lines.append(f"{local:%Y-%m-%d %H:%M} {entry.worker_name} {entry.type} {sign}{format_qty(entry.qty)}{note_suffix}")
    return "\n".join(lines)


def build_digest_message(
    local_date: date, totals: list[TypeTotals], low_items: list[Item], maxed_events: list[AlertEvent]
) -> str:
    totals_by_type = {t.type: t for t in totals}
    lines = [f"📊 Digest for {local_date:%Y-%m-%d}"]
    for type_ in _DIGEST_TYPE_ORDER:
        entry = totals_by_type.get(type_)
        count = entry.count if entry else 0
        qty_sum = entry.qty_sum if entry else Decimal("0")
        lines.append(f"{_DIGEST_TYPE_LABELS[type_]}: {count} (qty {format_qty(qty_sum)})")

    if low_items:
        lines.append(f"📉 Low stock ({len(low_items)}): " + ", ".join(item.code for item in low_items))
    else:
        lines.append("📉 Low stock: none")

    if maxed_events:
        lines.append(f"⚠️ Unacknowledged after max escalations ({len(maxed_events)}):")
        lines += [f"- {event.message}" for event in maxed_events]

    return "\n".join(lines)


def build_additem_reply(item: Item) -> str:
    return f"✅ Added {item.code} — {item.name} ({item.unit}), threshold {format_qty(item.reorder_threshold)}."


def build_setthreshold_reply(item: Item) -> str:
    return f"✅ {item.code} threshold set to {format_qty(item.reorder_threshold)} {item.unit}."


def build_adduser_reply(worker: Worker) -> str:
    return f"✅ Added {worker.name} as {worker.role} (ID {worker.telegram_id})."


def build_count_reply(item: Item, old_qty: Decimal, new_qty: Decimal) -> str:
    delta = new_qty - old_qty
    if delta == 0:
        return f"✅ {item.code} already matches: {format_qty(old_qty)} {item.unit}. No change made."
    sign = "+" if delta > 0 else ""
    return (
        f"✅ Count recorded: {item.code} was {format_qty(old_qty)}, "
        f"now {format_qty(new_qty)} {item.unit} ({sign}{format_qty(delta)})."
    )


# ── async handlers ───────────────────────────────────────────────────────


async def low_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    worker: Worker = context.user_data["worker"]
    message = update.effective_message
    if worker.role != "pic":
        await message.reply_text(PIC_ONLY_TEXT)
        return

    pool = context.bot_data["pool"]
    try:
        async with pool.connection() as conn:
            items = await get_low_stock_items(conn)
    except Exception:
        logger.exception("low failed telegram_id=%s", worker.telegram_id)
        await message.reply_text(DB_ERROR_TEXT)
        return

    await message.reply_text(build_low_stock_reply(items))


async def stock_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    worker: Worker = context.user_data["worker"]
    message = update.effective_message
    if worker.role != "pic":
        await message.reply_text(PIC_ONLY_TEXT)
        return

    if not context.args:
        await message.reply_text(USAGE_STOCK)
        return
    item_query = context.args[0]

    config = context.bot_data["config"]
    pool = context.bot_data["pool"]
    try:
        async with pool.connection() as conn:
            match = await resolve_item(conn, item_query)
            if match.item is None:
                await message.reply_text(build_item_not_found_reply(item_query, match.suggestion, "stock"))
                return
            item = match.item
            entries = await get_recent_transactions_for_item(conn, item.id)
    except Exception:
        logger.exception("stock failed telegram_id=%s item=%s", worker.telegram_id, item_query)
        await message.reply_text(DB_ERROR_TEXT)
        return

    await message.reply_text(build_stock_reply(item, entries, config.site_tz))


async def digest_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    worker: Worker = context.user_data["worker"]
    message = update.effective_message
    if worker.role != "pic":
        await message.reply_text(PIC_ONLY_TEXT)
        return

    config = context.bot_data["config"]
    pool = context.bot_data["pool"]
    try:
        async with pool.connection() as conn:
            start, end, local_date = digest_window_for(config.site_tz)
            totals = await get_totals_since(conn, start, end)
            low_items = await get_low_stock_items(conn)
            maxed_events = await get_unacknowledged_after_max_escalations(conn)
    except Exception:
        logger.exception("digest failed telegram_id=%s", worker.telegram_id)
        await message.reply_text(DB_ERROR_TEXT)
        return

    await message.reply_text(build_digest_message(local_date, totals, low_items, maxed_events))


async def additem_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    worker: Worker = context.user_data["worker"]
    message = update.effective_message
    if worker.role != "pic":
        await message.reply_text(PIC_ONLY_TEXT)
        return

    parsed = parse_additem_args(context.args)
    if parsed is None:
        await message.reply_text(USAGE_ADDITEM)
        return
    code, unit, threshold_text, name = parsed
    if not name:
        await message.reply_text(USAGE_ADDITEM)
        return
    if " " in code:
        await message.reply_text(ITEM_CODE_HAS_SPACES_TEXT)
        return

    threshold = parse_qty(threshold_text)
    if threshold is None or threshold < 0:
        await message.reply_text(THRESHOLD_NOT_VALID_TEXT)
        return

    pool = context.bot_data["pool"]
    try:
        async with pool.connection() as conn:
            if await item_code_exists(conn, code):
                await message.reply_text(f"⚠️ Item code '{code}' already exists.")
                return
            item = await insert_item(conn, code=code, name=name, unit=unit, reorder_threshold=threshold)
    except Exception:
        logger.exception("additem failed telegram_id=%s code=%s", worker.telegram_id, code)
        await message.reply_text(DB_ERROR_TEXT)
        return

    logger.info("additem telegram_id=%s code=%s threshold=%s", worker.telegram_id, code, threshold)
    await message.reply_text(build_additem_reply(item))


async def setthreshold_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    worker: Worker = context.user_data["worker"]
    message = update.effective_message
    if worker.role != "pic":
        await message.reply_text(PIC_ONLY_TEXT)
        return

    parsed = parse_setthreshold_args(context.args)
    if parsed is None:
        await message.reply_text(USAGE_SETTHRESHOLD)
        return
    item_query, threshold_text = parsed

    threshold = parse_qty(threshold_text)
    if threshold is None or threshold < 0:
        await message.reply_text(THRESHOLD_NOT_VALID_TEXT)
        return

    pool = context.bot_data["pool"]
    try:
        async with pool.connection() as conn:
            match = await resolve_item(conn, item_query)
            if match.item is None:
                await message.reply_text(
                    build_item_not_found_reply(item_query, match.suggestion, "setthreshold", threshold_text)
                )
                return
            item = await update_item_threshold(conn, match.item.id, threshold)
    except Exception:
        logger.exception("setthreshold failed telegram_id=%s item=%s", worker.telegram_id, item_query)
        await message.reply_text(DB_ERROR_TEXT)
        return

    logger.info("setthreshold telegram_id=%s item=%s threshold=%s", worker.telegram_id, item.code, threshold)
    await message.reply_text(build_setthreshold_reply(item))


async def adduser_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    worker: Worker = context.user_data["worker"]
    message = update.effective_message
    if worker.role != "pic":
        await message.reply_text(PIC_ONLY_TEXT)
        return

    parsed = parse_adduser_args(context.args)
    if parsed is None:
        await message.reply_text(USAGE_ADDUSER)
        return
    telegram_id_text, name, role_text = parsed

    role = role_text.strip().lower()
    if role not in _VALID_ROLES:
        await message.reply_text(USAGE_ADDUSER)
        return

    try:
        telegram_id = int(telegram_id_text)
    except ValueError:
        await message.reply_text(USAGE_ADDUSER)
        return
    if telegram_id <= 0:
        await message.reply_text(USAGE_ADDUSER)
        return

    pool = context.bot_data["pool"]
    try:
        async with pool.connection() as conn:
            if role == "pic":
                existing_pic = await get_active_pic(conn)
                if existing_pic is not None:
                    await message.reply_text(
                        f"⚠️ {existing_pic.name} is already the active PIC — only one is supported at a time."
                    )
                    return
            if await telegram_id_exists(conn, telegram_id):
                await message.reply_text(f"⚠️ ID {telegram_id} is already registered.")
                return
            new_worker = await insert_worker(conn, telegram_id=telegram_id, name=name, role=role)
    except Exception:
        logger.exception("adduser failed telegram_id=%s target_telegram_id=%s", worker.telegram_id, telegram_id_text)
        await message.reply_text(DB_ERROR_TEXT)
        return

    logger.info("adduser telegram_id=%s new_telegram_id=%s role=%s", worker.telegram_id, telegram_id, role)
    await message.reply_text(build_adduser_reply(new_worker))


async def count_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """`/count <item> <actual_qty>` — KIV.md's now-settled adjustment item:
    the PIC reports what they physically counted, and the bot computes and
    ledgers the delta as adjustment_up/adjustment_down, whichever applies.
    """
    worker: Worker = context.user_data["worker"]
    message = update.effective_message
    if worker.role != "pic":
        await message.reply_text(PIC_ONLY_TEXT)
        return

    parsed = parse_count_args(context.args)
    if parsed is None:
        await message.reply_text(USAGE_COUNT)
        return
    item_query, actual_qty_text = parsed

    actual_qty = parse_qty(actual_qty_text)
    if actual_qty is None or actual_qty < 0:
        await message.reply_text(COUNT_QTY_NOT_VALID_TEXT)
        return

    pool = context.bot_data["pool"]
    try:
        async with pool.connection() as conn:
            match = await resolve_item(conn, item_query)
            if match.item is None:
                await message.reply_text(
                    build_item_not_found_reply(item_query, match.suggestion, "count", actual_qty_text)
                )
                return
            item = match.item
            old_qty = item.current_qty
            delta = actual_qty - old_qty

            if delta == 0:
                new_qty = old_qty
            else:
                type_ = _UP if delta > 0 else _DOWN
                result = await insert_transaction(
                    conn, item_id=item.id, worker_id=worker.id, type=type_, qty=abs(delta), note="physical count"
                )
                new_qty = result.item.current_qty
    except Exception:
        logger.exception("count failed telegram_id=%s item=%s qty=%s", worker.telegram_id, item_query, actual_qty_text)
        await message.reply_text(DB_ERROR_TEXT)
        return

    logger.info("count telegram_id=%s item=%s old_qty=%s new_qty=%s", worker.telegram_id, item.code, old_qty, new_qty)
    await message.reply_text(build_count_reply(item, old_qty, new_qty))
