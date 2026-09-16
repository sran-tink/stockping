"""`/start`, `/help`, and the registration gate they sit behind.

docs/bot-spec.md §7: "Unknown-senders check happens in a single
TypeHandler/filter before command handlers — one gate, not per-command."
`registration_gate` is that gate: it runs in handler group -1 (before any
CommandHandler), looks the sender up once, stashes the result in
`context.user_data["worker"]` for every handler downstream to reuse, and
stops propagation for unregistered senders on anything except the public
commands below.
"""

from __future__ import annotations

import logging

from telegram import Update
from telegram.constants import MessageEntityType
from telegram.ext import ApplicationHandlerStop, ContextTypes

from stockping.workers import Worker, get_worker_by_telegram_id

logger = logging.getLogger(__name__)

# Commands an unregistered sender may still reach. /start needs to run so it
# can explain how to register; /help is harmless to show before that.
PUBLIC_COMMANDS = {"start", "help"}

NOT_REGISTERED_TEXT = (
    "You're not registered. Ask your PIC to add you.\n"
    "Your ID: {telegram_id}"
)


def _command_name(update: Update) -> str | None:
    """The bare command word ('start', not '/start' or '/start@BotName'), or None."""
    message = update.effective_message
    if message is None or not message.text or not message.entities:
        return None
    first = message.entities[0]
    if first.type != MessageEntityType.BOT_COMMAND or first.offset != 0:
        return None
    command_text = message.text[first.offset : first.offset + first.length]
    return command_text[1:].split("@")[0].lower()


async def registration_gate(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    if user is None:
        return

    pool = context.bot_data["pool"]
    async with pool.connection() as conn:
        worker = await get_worker_by_telegram_id(conn, user.id)
    context.user_data["worker"] = worker

    if update.callback_query is not None:
        # `_command_name` below reads update.effective_message, which for a
        # CallbackQuery update resolves to the *original bot message* being
        # tapped — never a command — so it would always return None here
        # and silently skip the unregistered-sender block. Handle callback
        # queries on their own instead: an inline Yes/No/pick button from
        # an unregistered/unknown sender must not reach confirm_callback.
        if worker is None:
            logger.info("gate rejected telegram_id=%s callback reason=unregistered", user.id)
            await update.callback_query.answer(
                NOT_REGISTERED_TEXT.format(telegram_id=user.id), show_alert=True
            )
            raise ApplicationHandlerStop
        return

    message = update.effective_message
    if message is None:
        return

    command = _command_name(update)
    if command is None:
        # Plain text — nothing in milestone 1 consumes it yet.
        return

    if worker is None and command not in PUBLIC_COMMANDS:
        logger.info("gate rejected telegram_id=%s command=%s reason=unregistered", user.id, command)
        await message.reply_text(NOT_REGISTERED_TEXT.format(telegram_id=user.id))
        raise ApplicationHandlerStop


def build_start_reply(worker: Worker | None, telegram_id: int) -> str:
    if worker is None:
        return NOT_REGISTERED_TEXT.format(telegram_id=telegram_id)
    role_label = "PIC" if worker.role == "pic" else "worker"
    return f"👋 Welcome back, {worker.name} ({role_label})."


def build_help_text(role: str) -> str:
    lines = [
        "Use /menu to choose an action.",
        "",
        "You can also use typed shortcuts, for example:",
        "/use CUT-EM-006-4F 2",
        "",
        "To find an item, type a name, size, or code:",
        "6mm end mill, M6 screw, EDM wire, coolant.",
        "",
        "Available commands:",
        "/start — check registration and greet you",
        "/help — this message",
        "/menu — tap-based menu of actions",
        "/use <item> <qty> [note] — log usage (or /use alone to be guided)",
        "/restock <item> <qty> [note] — log a restock (or /restock alone to be guided)",
        "/request <item> <qty> [note] — request from the PIC (or /request alone to be guided)",
        "/report <damaged|missing> <item> <qty> [note] — report damage or a missing item (or /report alone to be guided)",
        "/list [search] — browse or search items and current stock",
    ]
    if role == "pic":
        lines += [
            "/low — items at or below threshold",
            "/stock <item> — current stock + recent history (or /stock alone to be guided)",
            "/digest — today's totals and outstanding alerts",
            "/additem <code> <unit> <threshold> <name...> — create an item",
            "/setthreshold <item> <qty> — update an item's reorder threshold",
            "/adduser <telegram_id> <name> <role> — register a worker or PIC",
            "/count <item> <actual_qty> — correct stock to match a physical count",
        ]
    return "\n".join(lines)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    worker: Worker | None = context.user_data.get("worker")
    reply = build_start_reply(worker, user.id)
    logger.info("start telegram_id=%s registered=%s", user.id, worker is not None)
    await update.effective_message.reply_text(reply)


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    worker: Worker | None = context.user_data.get("worker")
    role = worker.role if worker else "worker"
    text = build_help_text(role)
    logger.info("help telegram_id=%s role=%s", user.id, role)
    await update.effective_message.reply_text(text)
