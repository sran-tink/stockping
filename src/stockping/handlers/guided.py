"""`/menu` and the guided (button-driven) workflows for `/use`, `/request`,
`/report`, `/restock`, `/stock` (milestone 8, bot-spec.md §6a).

Hybrid behaviour: a typed command with its arguments still works exactly as
before (ledger.py/reports.py/pic.py are untouched). Only when a worker
invokes one of these five commands with *no* arguments — or taps its
`/menu` button — does the guided flow below start. Every guided flow ends
by handing off into the existing `stage_and_send_confirm` /
`handlers/confirm.py` Yes/No mechanism (the same one typed commands use),
so there is exactly one place that ever writes to the ledger or another
table — this module never imports or duplicates that logic.

State lives in the same `pending_actions` row typed commands stage into
(action_type='guided'), never in memory — crash-survivable per
docs/architecture.md §3.6. `payload["step"]` walks through:

    report -> "report_type" -> "search" -> "pick" -> "qty"[/"qty_text"] -> "note" -> (confirm handoff)
    use/request/restock/stock -> "search" -> "pick" -> "qty"[/"qty_text"] -> "note" -> (confirm handoff)
    stock's "pick" step ends the flow directly (read-only detail, no qty/note/confirm).

Every button and free-text step re-validates against the stored
`prompt_message_id` (a stale/superseded message's buttons can't resume an
already-completed or already-cancelled flow) — same idiom as
pending_actions.claim_pending_action's prompt_message_id match.
"""

from __future__ import annotations

import logging
from decimal import Decimal

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from stockping.alert_events import get_unacknowledged_after_max_escalations
from stockping.handlers.basic import build_help_text
from stockping.handlers.common import DB_ERROR_TEXT, PIC_ONLY_TEXT, QTY_NOT_POSITIVE_TEXT, format_qty, parse_qty
from stockping.handlers.keyboards import stage_and_send_confirm
from stockping.handlers.ledger import (
    RESTOCK_CANCELLED_TEXT,
    USE_CANCELLED_TEXT,
    build_restock_stage_prompt,
    build_use_stage_prompt,
    restock_command,
    use_command,
)
from stockping.handlers.pic import (
    build_digest_message,
    build_low_stock_reply,
    build_stock_reply,
    digest_window_for,
    get_low_stock_items,
    stock_command,
)
from stockping.handlers.reports import (
    REPORT_CANCELLED_TEXT,
    REQUEST_CANCELLED_TEXT,
    build_report_stage_prompt,
    build_request_stage_prompt,
    parse_report_kind,
    report_command,
    request_command,
)
from stockping.items import Item, get_item_by_id, search_items
from stockping.pending_actions import (
    PendingAction,
    claim_pending_action,
    get_pending_action,
    set_pending_action_message_id,
    upsert_pending_action,
)
from stockping.transactions import get_recent_transactions_for_item, get_totals_since
from stockping.workers import Worker

logger = logging.getLogger(__name__)

NOT_REGISTERED_CALLBACK_TEXT = "You're not registered."
GUIDED_EXPIRED_TEXT = "This step has expired or was already completed. Start again with /menu."
ITEM_GONE_TEXT = "⚠️ That item is no longer available. Start again with /menu."
QTY_NOT_NUMERIC_TEXT = "Please type a plain number for the quantity."
SEARCH_PROMPT = "Type an item name, size, or code to search:"
REPORT_TYPE_PROMPT = "What are you reporting?"
PICK_PROMPT = "Which item do you mean?"
NOTE_PROMPT = "Add a note? (optional — you can type one, or tap Skip.)"
QTY_TEXT_PROMPT = "Type a quantity (a plain number):"
STOCK_CANCELLED_TEXT = "❌ Cancelled."

_FLOWS = ("use", "request", "report", "restock", "stock")

_CANCELLED_TEXT = {
    "use": USE_CANCELLED_TEXT,
    "restock": RESTOCK_CANCELLED_TEXT,
    "request": REQUEST_CANCELLED_TEXT,
    "report": REPORT_CANCELLED_TEXT,
    "stock": STOCK_CANCELLED_TEXT,
}

# PIC/admin-only guided entries — matches the existing typed-command
# permission for /stock (pic.py) and the milestone 8 requirement that only
# PIC/admin may reach guided restock. Typed `/restock <item> <qty>` itself
# is deliberately left open to any worker (bot-spec.md §2: "Available to
# any active worker in v1 (trust model; revisit in v2)") — this milestone
# only tightens the *new* guided/menu entry points, not the existing typed
# shortcut, per the "do not change existing typed command behaviour"
# constraint.
_PIC_ONLY_FLOWS = {"restock", "stock"}


# ── /menu ──────────────────────────────────────────────────────────────

MENU_TEXT = "StockPing Menu\nChoose an action:"


def build_worker_menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("📦 Use Item", callback_data="menu:use"), InlineKeyboardButton("📩 Request Stock", callback_data="menu:request")],
            [InlineKeyboardButton("⚠️ Report Issue", callback_data="menu:report"), InlineKeyboardButton("❓ Help", callback_data="menu:help")],
        ]
    )


def build_pic_menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("📦 Use Item", callback_data="menu:use"), InlineKeyboardButton("➕ Restock", callback_data="menu:restock")],
            [InlineKeyboardButton("📩 Request Stock", callback_data="menu:request"), InlineKeyboardButton("🔎 Check Stock", callback_data="menu:stock")],
            [InlineKeyboardButton("⚠️ Report Issue", callback_data="menu:report"), InlineKeyboardButton("📉 Low Stock", callback_data="menu:low")],
            [InlineKeyboardButton("📋 Daily Digest", callback_data="menu:digest"), InlineKeyboardButton("❓ Help", callback_data="menu:help")],
        ]
    )


def build_menu_keyboard(role: str) -> InlineKeyboardMarkup:
    return build_pic_menu_keyboard() if role == "pic" else build_worker_menu_keyboard()


async def menu_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    worker: Worker = context.user_data["worker"]
    await update.effective_message.reply_text(MENU_TEXT, reply_markup=build_menu_keyboard(worker.role))


async def menu_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    worker: Worker | None = context.user_data.get("worker")
    if worker is None:
        # registration_gate should already have stopped this — defense in depth.
        await query.answer(NOT_REGISTERED_CALLBACK_TEXT, show_alert=True)
        return

    action = (query.data or "").split(":", 1)[-1]

    if action == "help":
        await query.answer()
        await query.edit_message_text(build_help_text(worker.role))
        return

    if action in ("low", "digest") or action in _PIC_ONLY_FLOWS:
        if worker.role != "pic":
            await query.answer(PIC_ONLY_TEXT, show_alert=True)
            return

    pool = context.bot_data["pool"]

    if action == "low":
        await query.answer()
        async with pool.connection() as conn:
            items = await get_low_stock_items(conn)
        await query.edit_message_text(build_low_stock_reply(items))
        return

    if action == "digest":
        await query.answer()
        config = context.bot_data["config"]
        async with pool.connection() as conn:
            start, end, local_date = digest_window_for(config.site_tz)
            totals = await get_totals_since(conn, start, end)
            low_items = await get_low_stock_items(conn)
            maxed_events = await get_unacknowledged_after_max_escalations(conn)
        await query.edit_message_text(build_digest_message(local_date, totals, low_items, maxed_events))
        return

    if action in _FLOWS:
        await query.answer()
        try:
            async with pool.connection() as conn:
                prompt, keyboard = await _stage_flow_entry(conn, telegram_id=worker.telegram_id, flow=action)
                await query.edit_message_text(prompt, reply_markup=keyboard)
                await set_pending_action_message_id(conn, worker.telegram_id, query.message.message_id)
        except Exception:
            logger.exception("menu entry failed telegram_id=%s action=%s", worker.telegram_id, action)
            await query.edit_message_text(DB_ERROR_TEXT)
        return

    await query.answer()


# ── shared flow-entry staging ────────────────────────────────────────────


def build_cancel_keyboard(flow: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("❌ Cancel", callback_data=f"{flow}:cancel")]])


def build_report_type_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("🔧 Damaged", callback_data="report:type:damaged"), InlineKeyboardButton("❓ Missing", callback_data="report:type:missing")],
            [InlineKeyboardButton("❌ Cancel", callback_data="report:cancel")],
        ]
    )


def build_search_again_keyboard(flow: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("🔎 Search Again", callback_data="search:again")],
            [InlineKeyboardButton("❌ Cancel", callback_data="search:cancel")],
        ]
    )


def _item_button_label(item: Item) -> str:
    label = f"{item.name} — {format_qty(item.current_qty)} {item.unit}"
    return label if len(label) <= 60 else label[:57] + "..."


def build_pick_keyboard_for_items(flow: str, items: list[Item]) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(_item_button_label(item), callback_data=f"{flow}:item:{item.id}")] for item in items]
    rows.append([InlineKeyboardButton("❌ Cancel", callback_data=f"{flow}:cancel")])
    return InlineKeyboardMarkup(rows)


def build_qty_keyboard(flow: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("1", callback_data=f"{flow}:qty:1"), InlineKeyboardButton("2", callback_data=f"{flow}:qty:2"), InlineKeyboardButton("3", callback_data=f"{flow}:qty:3")],
            [InlineKeyboardButton("Other quantity", callback_data=f"{flow}:qty:other")],
            [InlineKeyboardButton("❌ Cancel", callback_data=f"{flow}:cancel")],
        ]
    )


def build_note_keyboard(flow: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("Skip", callback_data=f"{flow}:note:skip")],
            [InlineKeyboardButton("❌ Cancel", callback_data=f"{flow}:cancel")],
        ]
    )


def _no_results_text(query: str) -> str:
    return (
        f"No item found for “{query}”.\n\n"
        "Try a shorter name, size, or item code.\n"
        "Examples: 6mm end mill, M6 screw, EDM wire, coolant."
    )


def _qty_prompt(item: Item) -> str:
    return f"{item.code} — {format_qty(item.current_qty)} {item.unit} available.\nChoose a quantity:"


async def _stage_flow_entry(conn, *, telegram_id: int, flow: str) -> tuple[str, InlineKeyboardMarkup]:
    step = "report_type" if flow == "report" else "search"
    payload = {"flow": flow, "step": step}
    prompt = REPORT_TYPE_PROMPT if flow == "report" else SEARCH_PROMPT
    keyboard = build_report_type_keyboard() if flow == "report" else build_cancel_keyboard(flow)
    await upsert_pending_action(conn, telegram_id=telegram_id, action_type="guided", payload=payload, prompt=prompt)
    return prompt, keyboard


async def _start_flow_from_command(update: Update, context: ContextTypes.DEFAULT_TYPE, flow: str) -> None:
    worker: Worker = context.user_data["worker"]
    message = update.effective_message
    if flow in _PIC_ONLY_FLOWS and worker.role != "pic":
        await message.reply_text(PIC_ONLY_TEXT)
        return

    pool = context.bot_data["pool"]
    try:
        async with pool.connection() as conn:
            prompt, keyboard = await _stage_flow_entry(conn, telegram_id=worker.telegram_id, flow=flow)
            sent = await message.reply_text(prompt, reply_markup=keyboard)
            await set_pending_action_message_id(conn, worker.telegram_id, sent.message_id)
    except Exception:
        logger.exception("guided entry failed telegram_id=%s flow=%s", worker.telegram_id, flow)
        await message.reply_text(DB_ERROR_TEXT)


# ── hybrid command wrappers (registered in __main__.py in place of the
# plain typed-command handlers — the typed handlers themselves are
# untouched and called as-is whenever arguments are present) ────────────


async def use_command_entry(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if context.args:
        await use_command(update, context)
    else:
        await _start_flow_from_command(update, context, "use")


async def restock_command_entry(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if context.args:
        await restock_command(update, context)
    else:
        await _start_flow_from_command(update, context, "restock")


async def request_command_entry(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if context.args:
        await request_command(update, context)
    else:
        await _start_flow_from_command(update, context, "request")


async def report_command_entry(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if context.args:
        await report_command(update, context)
    else:
        await _start_flow_from_command(update, context, "report")


async def stock_command_entry(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if context.args:
        await stock_command(update, context)
    else:
        await _start_flow_from_command(update, context, "stock")


# ── finalize: hand off to the existing confirm-before-write mechanism ───


async def _finalize(conn, message, *, worker: Worker, pending: PendingAction, note: str | None) -> None:
    payload = pending.payload
    flow = payload["flow"]

    if flow in _PIC_ONLY_FLOWS and worker.role != "pic":
        await claim_pending_action(conn, worker.telegram_id)
        await message.reply_text(PIC_ONLY_TEXT)
        return

    item = await get_item_by_id(conn, payload["item_id"])
    if item is None:
        await claim_pending_action(conn, worker.telegram_id)
        await message.reply_text(ITEM_GONE_TEXT)
        return

    qty = Decimal(payload["qty"])
    action_payload = {"item_id": item.id, "item_code": item.code, "qty": str(qty), "note": note}

    if flow == "use":
        prompt = build_use_stage_prompt(item, qty, item.current_qty - qty)
    elif flow == "restock":
        prompt = build_restock_stage_prompt(item, qty, item.current_qty + qty)
    elif flow == "request":
        prompt = build_request_stage_prompt(item, qty)
    elif flow == "report":
        type_ = payload["report_type"]
        action_payload["type"] = type_
        prompt = build_report_stage_prompt(item, qty, type_)
    else:
        logger.error("guided finalize called for a flow with no confirm step: %s", flow)
        await claim_pending_action(conn, worker.telegram_id)
        await message.reply_text(DB_ERROR_TEXT)
        return

    await stage_and_send_confirm(
        conn, message, telegram_id=worker.telegram_id, action_type=flow, payload=action_payload, prompt=prompt
    )


async def _advance_to_note(conn, telegram_id: int, pending: PendingAction, qty: Decimal, message_id: int) -> None:
    payload = dict(pending.payload)
    payload["step"] = "note"
    payload["qty"] = str(qty)
    await upsert_pending_action(
        conn, telegram_id=telegram_id, action_type="guided", payload=payload,
        prompt=NOTE_PROMPT, prompt_message_id=message_id,
    )


# ── button-driven steps ───────────────────────────────────────────────────


async def guided_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    worker: Worker | None = context.user_data.get("worker")
    data = query.data or ""

    if worker is None:
        await query.answer(NOT_REGISTERED_CALLBACK_TEXT, show_alert=True)
        return

    parts = data.split(":")
    pool = context.bot_data["pool"]
    try:
        async with pool.connection() as conn:
            pending = await get_pending_action(conn, worker.telegram_id)
            if pending is None or pending.action_type != "guided" or query.message.message_id != pending.prompt_message_id:
                await query.answer()
                await query.edit_message_text(GUIDED_EXPIRED_TEXT)
                return

            flow = pending.payload["flow"]
            step = pending.payload.get("step")

            if parts[0] == "search":
                await query.answer()
                sub = parts[1]
                if sub == "cancel":
                    await claim_pending_action(conn, worker.telegram_id, prompt_message_id=query.message.message_id)
                    await query.edit_message_text(_CANCELLED_TEXT.get(flow, STOCK_CANCELLED_TEXT))
                    return
                if sub == "again":
                    await query.edit_message_text(SEARCH_PROMPT, reply_markup=build_cancel_keyboard(flow))
                    return
                return

            if parts[0] != flow:
                await query.answer()
                await query.edit_message_text(GUIDED_EXPIRED_TEXT)
                return

            sub = parts[1]
            await query.answer()

            if sub == "cancel":
                await claim_pending_action(conn, worker.telegram_id, prompt_message_id=query.message.message_id)
                await query.edit_message_text(_CANCELLED_TEXT.get(flow, STOCK_CANCELLED_TEXT))
                return

            if sub == "type" and flow == "report" and step == "report_type":
                report_type = parse_report_kind(parts[2])
                if report_type is None:
                    await query.edit_message_text(GUIDED_EXPIRED_TEXT)
                    return
                payload = dict(pending.payload)
                payload["step"] = "search"
                payload["report_type"] = report_type
                await upsert_pending_action(
                    conn, telegram_id=worker.telegram_id, action_type="guided", payload=payload,
                    prompt=SEARCH_PROMPT, prompt_message_id=query.message.message_id,
                )
                await query.edit_message_text(SEARCH_PROMPT, reply_markup=build_cancel_keyboard(flow))
                return

            if sub == "item" and step == "pick":
                try:
                    item_id = int(parts[2])
                except ValueError:
                    await query.edit_message_text(ITEM_GONE_TEXT)
                    return
                if item_id not in pending.payload.get("candidate_ids", []):
                    await query.edit_message_text(ITEM_GONE_TEXT)
                    return

                item = await get_item_by_id(conn, item_id)
                if item is None:
                    await query.edit_message_text(ITEM_GONE_TEXT)
                    return

                if flow == "stock":
                    await claim_pending_action(conn, worker.telegram_id, prompt_message_id=query.message.message_id)
                    config = context.bot_data["config"]
                    entries = await get_recent_transactions_for_item(conn, item.id)
                    await query.edit_message_text(build_stock_reply(item, entries, config.site_tz))
                    return

                payload = dict(pending.payload)
                payload["step"] = "qty"
                payload["item_id"] = item.id
                payload["item_code"] = item.code
                prompt = _qty_prompt(item)
                await upsert_pending_action(
                    conn, telegram_id=worker.telegram_id, action_type="guided", payload=payload,
                    prompt=prompt, prompt_message_id=query.message.message_id,
                )
                await query.edit_message_text(prompt, reply_markup=build_qty_keyboard(flow))
                return

            if sub == "qty" and step == "qty":
                if parts[2] == "other":
                    payload = dict(pending.payload)
                    payload["step"] = "qty_text"
                    await upsert_pending_action(
                        conn, telegram_id=worker.telegram_id, action_type="guided", payload=payload,
                        prompt=QTY_TEXT_PROMPT, prompt_message_id=query.message.message_id,
                    )
                    await query.edit_message_text(QTY_TEXT_PROMPT, reply_markup=build_cancel_keyboard(flow))
                    return

                qty = Decimal(parts[2])
                await _advance_to_note(conn, worker.telegram_id, pending, qty, query.message.message_id)
                await query.edit_message_text(NOTE_PROMPT, reply_markup=build_note_keyboard(flow))
                return

            if sub == "note" and len(parts) > 2 and parts[2] == "skip" and step == "note":
                await _finalize(conn, query.message, worker=worker, pending=pending, note=None)
                return

            await query.edit_message_text(GUIDED_EXPIRED_TEXT)
    except Exception:
        logger.exception("guided callback failed telegram_id=%s data=%s", worker.telegram_id, data)
        try:
            await query.edit_message_text(DB_ERROR_TEXT)
        except TelegramError:
            pass


# ── free-text-driven steps (search query, custom quantity, note) ────────


async def guided_text_reply(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """True if this plain-text message was consumed as a guided-flow step.
    Called from handlers/alerts.py's plain_text_reply before confirm.py's
    Y/N fallback (bot-spec.md §7's precedence chain) — a 'guided'
    pending_actions row has no Y/N meaning,
    so confirmation_reply must never see it (see its own action_type guard).
    """
    message = update.effective_message
    if message is None or not message.text:
        return False
    worker: Worker | None = context.user_data.get("worker")
    if worker is None:
        return False

    pool = context.bot_data["pool"]
    try:
        async with pool.connection() as conn:
            pending = await get_pending_action(conn, worker.telegram_id)
            if pending is None or pending.action_type != "guided":
                return False

            flow = pending.payload["flow"]
            step = pending.payload.get("step")

            if step == "search":
                text = message.text.strip()
                items = await search_items(conn, text)
                if not items:
                    sent = await message.reply_text(
                        _no_results_text(text), reply_markup=build_search_again_keyboard(flow)
                    )
                    # Its Search Again / Cancel buttons live on this new
                    # message — stamp it, or guided_callback's
                    # prompt_message_id check rejects them as stale.
                    await set_pending_action_message_id(conn, worker.telegram_id, sent.message_id)
                    return True
                payload = dict(pending.payload)
                payload["step"] = "pick"
                payload["candidate_ids"] = [item.id for item in items]
                sent = await message.reply_text(PICK_PROMPT, reply_markup=build_pick_keyboard_for_items(flow, items))
                await upsert_pending_action(
                    conn, telegram_id=worker.telegram_id, action_type="guided", payload=payload,
                    prompt=PICK_PROMPT, prompt_message_id=sent.message_id,
                )
                return True

            if step == "qty_text":
                qty = parse_qty(message.text)
                if qty is None:
                    await message.reply_text(QTY_NOT_NUMERIC_TEXT)
                    return True
                if qty <= 0:
                    await message.reply_text(QTY_NOT_POSITIVE_TEXT)
                    return True
                await _advance_to_note(conn, worker.telegram_id, pending, qty, pending.prompt_message_id)
                try:
                    await context.bot.edit_message_text(
                        NOTE_PROMPT,
                        chat_id=update.effective_chat.id,
                        message_id=pending.prompt_message_id,
                        reply_markup=build_note_keyboard(flow),
                    )
                except TelegramError:
                    pass
                return True

            if step == "note":
                note = message.text.strip() or None
                await _finalize(conn, message, worker=worker, pending=pending, note=note)
                return True

            return False
    except Exception:
        logger.exception("guided text step failed telegram_id=%s", worker.telegram_id)
        await message.reply_text(DB_ERROR_TEXT)
        return True
