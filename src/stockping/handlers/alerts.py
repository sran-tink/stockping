"""Alert acknowledgment (the PIC's ✅ Acknowledge button), and the
plain-text dispatcher for non-command messages.

Acknowledgment is a button, not a reply-to: every damage/missing alert DM
and each of its escalation reminders carries an `ack:<alert_event_id>`
button (handlers/keyboards.py's build_ack_keyboard), so any copy the PIC
taps resolves the same alert_events row. Matching replies by Telegram
message id couldn't do that — message ids are only unique per chat, and
each reminder is a new message.

bot-spec.md §7's fixed precedence for plain-text messages: (1) sender has
an in-progress guided flow (milestone 8) awaiting free text -> guided-flow
path; (2) else sender has a pending_actions row and the text is Y/N ->
confirmation path (handlers/confirm.py's confirmation_reply); (3) else
ignore.
"""

from __future__ import annotations

import logging

from telegram import Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from stockping.alert_events import acknowledge_alert_event
from stockping.handlers.common import DB_ERROR_TEXT
from stockping.handlers.confirm import confirmation_reply
from stockping.handlers.guided import guided_text_reply
from stockping.handlers.keyboards import ACK_DATA_PREFIX
from stockping.workers import Worker

logger = logging.getLogger(__name__)

ACK_DONE_TEXT = "✅ Acknowledged."
ACK_ALREADY_TEXT = "Already acknowledged."
ACK_PIC_ONLY_TEXT = "Only the PIC can acknowledge alerts."


async def ack_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    worker: Worker | None = context.user_data.get("worker")
    if worker is None or worker.role != "pic":
        await query.answer(ACK_PIC_ONLY_TEXT, show_alert=True)
        return

    try:
        alert_event_id = int((query.data or "")[len(ACK_DATA_PREFIX):])
    except ValueError:
        await query.answer()
        return

    pool = context.bot_data["pool"]
    try:
        async with pool.connection() as conn:
            event = await acknowledge_alert_event(conn, alert_event_id)
    except Exception:
        logger.exception("alert-ack failed alert_event_id=%s", alert_event_id)
        await query.answer(DB_ERROR_TEXT, show_alert=True)
        return

    if event is None:
        # Already acknowledged via another copy (original vs. a reminder).
        await query.answer(ACK_ALREADY_TEXT)
    else:
        logger.info("alert acknowledged alert_event_id=%s item_id=%s type=%s", event.id, event.item_id, event.type)
        await query.answer(ACK_DONE_TEXT)
    # Either way this copy is done — drop its button, keep the alert text.
    # A fast double-tap reaches here after the first tap already removed it,
    # and Telegram rejects the no-op edit ("message is not modified").
    try:
        await query.edit_message_reply_markup(reply_markup=None)
    except TelegramError:
        pass


async def plain_text_reply(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await guided_text_reply(update, context):
        return
    await confirmation_reply(update, context)
