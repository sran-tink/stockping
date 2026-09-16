"""`/list [search]` — browse/search items and current stock (bot-spec.md
§2, FR-5 in prd.md). Available to any registered worker, not PIC-only.

Parsing/formatting are kept as pure functions, no Update/Context/DB — same
split as handlers/ledger.py and handlers/pic.py.
"""

from __future__ import annotations

import logging

from telegram import Update
from telegram.ext import ContextTypes

from stockping.handlers.common import DB_ERROR_TEXT, format_qty
from stockping.items import Item, list_items
from stockping.workers import Worker

logger = logging.getLogger(__name__)

# bot-spec.md §2: "max 10 per message, buttons or 'more' hints for longer
# lists" — this implements the "more hint" half of that.
MAX_LIST_ITEMS = 10


def _item_line(item: Item) -> str:
    is_low = item.reorder_threshold is not None and item.current_qty <= item.reorder_threshold
    marker = " (LOW)" if is_low else ""
    return f"{item.code} — {format_qty(item.current_qty)} {item.unit}{marker}"


def build_list_reply(items: list[Item], search: str | None) -> str:
    if not items:
        return f"❓ No items match '{search}'." if search else "No items yet."

    shown = items[:MAX_LIST_ITEMS]
    lines = [_item_line(item) for item in shown]

    remaining = len(items) - len(shown)
    if remaining > 0:
        lines.append(f"…and {remaining} more. Narrow it down: /list <search>")

    return "\n".join(lines)


async def list_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    worker: Worker = context.user_data["worker"]
    message = update.effective_message
    search = " ".join(context.args) if context.args else None

    pool = context.bot_data["pool"]
    try:
        async with pool.connection() as conn:
            items = await list_items(conn, search)
    except Exception:
        logger.exception("list failed telegram_id=%s search=%s", worker.telegram_id, search)
        await message.reply_text(DB_ERROR_TEXT)
        return

    logger.info("list telegram_id=%s search=%s results=%s", worker.telegram_id, search, len(items))
    await message.reply_text(build_list_reply(items, search))
