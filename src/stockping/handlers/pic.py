"""PIC-only commands: `/low`, `/stock`, `/digest` (read-only, unchanged),
plus `/additem`, `/setthreshold`, `/adduser`, `/count` — bot-spec.md §3,
`/adduser`/`/count` from KIV.md's now-settled items.

`/low`, `/stock`, `/digest` never write anything, so they still reply
immediately. The four write commands instead stage a Yes/No confirmation
(bot-spec.md §4a) — parse args, resolve the item if there is one (or stage
an inline item picker if ambiguous), build a prompt, and stage a
`pending_actions` row. `apply_additem`/`apply_setthreshold`/
`apply_adduser`/`apply_count` perform the actual write once the PIC
confirms — called only from handlers/confirm.py's dispatch table. Each
apply function re-runs the uniqueness/state checks its staging handler
already ran, since staging and applying are no longer the same call and
something could have changed in between (e.g. two staged `/additem`s for
the same code racing to confirm).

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
from stockping.handlers.keyboards import stage_and_send_confirm, stage_item_picker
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
USAGE_ADDITEM = "Usage: /additem <code> <unit> <threshold|none> <name...>"
USAGE_SETTHRESHOLD = "Usage: /setthreshold <item> <qty|none>"
USAGE_ADDUSER = "Usage: /adduser <telegram_id> <name> <role>"
USAGE_COUNT = "Usage: /count <item> <actual_qty>"
THRESHOLD_NOT_VALID_TEXT = "Threshold must be a number ≥ 0, or 'none' for no low-stock alert on this item."
NO_THRESHOLD_LABEL = "no low-stock alert"
COUNT_QTY_NOT_VALID_TEXT = "Count must be a number ≥ 0."
ITEM_CODE_HAS_SPACES_TEXT = "Item code can't contain spaces."
ADDITEM_CANCELLED_TEXT = "❌ Add item cancelled."
SETTHRESHOLD_CANCELLED_TEXT = "❌ Threshold change cancelled."
ADDUSER_CANCELLED_TEXT = "❌ Add user cancelled."
COUNT_CANCELLED_TEXT = "❌ Count cancelled."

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


# Sentinel distinct from None: parse_threshold's None return means "no
# low-stock alert" (a valid choice), so a separate marker is needed for
# "not parseable at all" — reusing None for both would make them
# indistinguishable to callers.
_THRESHOLD_INVALID = object()
_NO_THRESHOLD_KEYWORDS = {"none", "off", "-", "n/a", "na"}


def parse_threshold(text: str):
    """A reorder threshold (Decimal >= 0), `None` for "no low-stock alert
    on this item" (any of `_NO_THRESHOLD_KEYWORDS`, case-insensitive — some
    items sit at 0 qty routinely and aren't restocked on a schedule, so a
    threshold check isn't meaningful for them), or `_THRESHOLD_INVALID` if
    `text` is neither."""
    if text.strip().lower() in _NO_THRESHOLD_KEYWORDS:
        return None
    value = parse_qty(text)
    if value is None or value < 0:
        return _THRESHOLD_INVALID
    return value


def format_threshold(threshold: Decimal | None) -> str:
    return NO_THRESHOLD_LABEL if threshold is None else format_qty(threshold)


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
    threshold_suffix = NO_THRESHOLD_LABEL if item.reorder_threshold is None else f"threshold {format_qty(item.reorder_threshold)}"
    lines = [f"{item.code}: {format_qty(item.current_qty)} {item.unit} ({threshold_suffix})"]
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


def _threshold_phrase(threshold: Decimal | None) -> str:
    return NO_THRESHOLD_LABEL if threshold is None else f"threshold {format_qty(threshold)}"


def build_additem_reply(item: Item) -> str:
    return f"✅ Added {item.code} — {item.name} ({item.unit}), {_threshold_phrase(item.reorder_threshold)}."


def build_additem_stage_prompt(code: str, unit: str, threshold: Decimal | None, name: str) -> str:
    return f"Add {code} — {name} ({unit}), {_threshold_phrase(threshold)}?"


def build_setthreshold_reply(item: Item) -> str:
    if item.reorder_threshold is None:
        return f"✅ {item.code}'s low-stock alert is now off."
    return f"✅ {item.code} threshold set to {format_qty(item.reorder_threshold)} {item.unit}."


def build_setthreshold_stage_prompt(item: Item, threshold: Decimal | None) -> str:
    if threshold is None:
        return f"Turn off the low-stock alert for {item.code}?"
    return f"Set {item.code}'s threshold to {format_qty(threshold)} {item.unit}?"


def build_adduser_reply(worker: Worker) -> str:
    return f"✅ Added {worker.name} as {worker.role} (ID {worker.telegram_id})."


def build_adduser_stage_prompt(telegram_id: int, name: str, role: str) -> str:
    return f"Add {name} as {role} (ID {telegram_id})?"


def build_count_stage_prompt(item: Item, actual_qty: Decimal) -> str:
    return (
        f"Set {item.code}'s stock to {format_qty(actual_qty)} {item.unit} "
        f"(physical count, currently {format_qty(item.current_qty)})?"
    )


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

    threshold = parse_threshold(threshold_text)
    if threshold is _THRESHOLD_INVALID:
        await message.reply_text(THRESHOLD_NOT_VALID_TEXT)
        return

    pool = context.bot_data["pool"]
    try:
        async with pool.connection() as conn:
            if await item_code_exists(conn, code):
                await message.reply_text(f"⚠️ Item code '{code}' already exists.")
                return

            prompt = build_additem_stage_prompt(code, unit, threshold, name)
            payload = {"code": code, "unit": unit, "threshold": str(threshold) if threshold is not None else None, "name": name}
            await stage_and_send_confirm(
                conn, message, telegram_id=worker.telegram_id, action_type="additem", payload=payload, prompt=prompt
            )
    except Exception:
        logger.exception("additem staging failed telegram_id=%s code=%s", worker.telegram_id, code)
        await message.reply_text(DB_ERROR_TEXT)
        return

    logger.info("additem staged telegram_id=%s code=%s threshold=%s", worker.telegram_id, code, threshold)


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

    threshold = parse_threshold(threshold_text)
    if threshold is _THRESHOLD_INVALID:
        await message.reply_text(THRESHOLD_NOT_VALID_TEXT)
        return
    threshold_payload_str = str(threshold) if threshold is not None else None

    pool = context.bot_data["pool"]
    try:
        async with pool.connection() as conn:
            match = await resolve_item(conn, item_query)
            if match.item is None:
                if len(match.candidates) >= 2:
                    await stage_item_picker(
                        conn, message, telegram_id=worker.telegram_id,
                        candidates=match.candidates, resume_action_type="setthreshold",
                        resume_payload={"threshold": threshold_payload_str},
                    )
                    return
                await message.reply_text(
                    build_item_not_found_reply(item_query, match.suggestion, "setthreshold", threshold_text)
                )
                return
            item = match.item

            prompt = build_setthreshold_stage_prompt(item, threshold)
            payload = {"item_id": item.id, "item_code": item.code, "threshold": threshold_payload_str}
            await stage_and_send_confirm(
                conn, message, telegram_id=worker.telegram_id, action_type="setthreshold", payload=payload, prompt=prompt
            )
    except Exception:
        logger.exception("setthreshold staging failed telegram_id=%s item=%s", worker.telegram_id, item_query)
        await message.reply_text(DB_ERROR_TEXT)
        return

    logger.info("setthreshold staged telegram_id=%s item=%s threshold=%s", worker.telegram_id, item_query, threshold)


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
        target_telegram_id = int(telegram_id_text)
    except ValueError:
        await message.reply_text(USAGE_ADDUSER)
        return
    if target_telegram_id <= 0:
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
            if await telegram_id_exists(conn, target_telegram_id):
                await message.reply_text(f"⚠️ ID {target_telegram_id} is already registered.")
                return

            prompt = build_adduser_stage_prompt(target_telegram_id, name, role)
            payload = {"target_telegram_id": target_telegram_id, "name": name, "role": role}
            await stage_and_send_confirm(
                conn, message, telegram_id=worker.telegram_id, action_type="adduser", payload=payload, prompt=prompt
            )
    except Exception:
        logger.exception("adduser staging failed telegram_id=%s target_telegram_id=%s", worker.telegram_id, telegram_id_text)
        await message.reply_text(DB_ERROR_TEXT)
        return

    logger.info(
        "adduser staged telegram_id=%s target_telegram_id=%s role=%s", worker.telegram_id, target_telegram_id, role
    )


async def count_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """`/count <item> <actual_qty>` — KIV.md's now-settled adjustment item:
    the PIC reports what they physically counted; the delta against
    current stock is computed at confirm time (apply_count), not staged
    here, so a `/use` landing during the confirm window can't corrupt the
    count (see docs/bot-spec.md §4a).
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
                if len(match.candidates) >= 2:
                    await stage_item_picker(
                        conn, message, telegram_id=worker.telegram_id,
                        candidates=match.candidates, resume_action_type="count",
                        resume_payload={"actual_qty": str(actual_qty)},
                    )
                    return
                await message.reply_text(
                    build_item_not_found_reply(item_query, match.suggestion, "count", actual_qty_text)
                )
                return
            item = match.item

            prompt = build_count_stage_prompt(item, actual_qty)
            payload = {"item_id": item.id, "item_code": item.code, "actual_qty": str(actual_qty)}
            await stage_and_send_confirm(
                conn, message, telegram_id=worker.telegram_id, action_type="count", payload=payload, prompt=prompt
            )
    except Exception:
        logger.exception(
            "count staging failed telegram_id=%s item=%s qty=%s", worker.telegram_id, item_query, actual_qty_text
        )
        await message.reply_text(DB_ERROR_TEXT)
        return

    logger.info("count staged telegram_id=%s item=%s actual_qty=%s", worker.telegram_id, item_query, actual_qty)


# ── apply functions (the actual write — called only from confirm.py) ────


async def apply_additem(conn, *, bot, worker: Worker, payload: dict) -> str:
    """Re-checks item_code_exists even though the staging handler already
    did — a second /additem for the same code could have been staged and
    confirmed in between (TOCTOU)."""
    code = payload["code"]
    unit = payload["unit"]
    threshold = Decimal(payload["threshold"]) if payload["threshold"] is not None else None
    name = payload["name"]

    if await item_code_exists(conn, code):
        return f"⚠️ Item code '{code}' already exists."

    item = await insert_item(conn, code=code, name=name, unit=unit, reorder_threshold=threshold)
    logger.info("additem telegram_id=%s code=%s threshold=%s", worker.telegram_id, code, threshold)
    return build_additem_reply(item)


async def apply_setthreshold(conn, *, bot, worker: Worker, payload: dict) -> str:
    item_id = payload["item_id"]
    threshold = Decimal(payload["threshold"]) if payload["threshold"] is not None else None

    item = await update_item_threshold(conn, item_id, threshold)
    if item is None:
        return "⚠️ That item no longer exists."

    logger.info("setthreshold telegram_id=%s item_id=%s threshold=%s", worker.telegram_id, item_id, threshold)
    return build_setthreshold_reply(item)


async def apply_adduser(conn, *, bot, worker: Worker, payload: dict) -> str:
    """Re-checks telegram_id_exists and the single-active-PIC constraint
    even though the staging handler already did — another /adduser could
    have been staged and confirmed in between (TOCTOU)."""
    target_telegram_id = payload["target_telegram_id"]
    name = payload["name"]
    role = payload["role"]

    if role == "pic":
        existing_pic = await get_active_pic(conn)
        if existing_pic is not None:
            return f"⚠️ {existing_pic.name} is already the active PIC — only one is supported at a time."
    if await telegram_id_exists(conn, target_telegram_id):
        return f"⚠️ ID {target_telegram_id} is already registered."

    new_worker = await insert_worker(conn, telegram_id=target_telegram_id, name=name, role=role)
    logger.info("adduser telegram_id=%s new_telegram_id=%s role=%s", worker.telegram_id, target_telegram_id, role)
    return build_adduser_reply(new_worker)


async def apply_count(conn, *, bot, worker: Worker, payload: dict) -> str:
    """Recomputes the delta from the item's *live* current_qty, never from
    a value staged earlier — a /use or /restock landing during the confirm
    window must not be silently overwritten by a stale delta."""
    item_id = payload["item_id"]
    actual_qty = Decimal(payload["actual_qty"])

    async with conn.cursor() as cur:
        await cur.execute(
            "SELECT id, code, name, unit, current_qty, reorder_threshold, is_active FROM items WHERE id = %s",
            (item_id,),
        )
        row = await cur.fetchone()
    if row is None:
        return "⚠️ That item no longer exists."
    item = Item(**row)
    old_qty = item.current_qty
    delta = actual_qty - old_qty

    if delta == 0:
        return build_count_reply(item, old_qty, old_qty)

    type_ = _UP if delta > 0 else _DOWN
    result = await insert_transaction(
        conn, item_id=item.id, worker_id=worker.id, type=type_, qty=abs(delta), note="physical count"
    )
    new_qty = result.item.current_qty

    logger.info("count telegram_id=%s item_id=%s old_qty=%s new_qty=%s", worker.telegram_id, item_id, old_qty, new_qty)
    return build_count_reply(item, old_qty, new_qty)
