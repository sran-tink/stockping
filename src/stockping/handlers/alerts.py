"""Reply-to-alert acknowledgment, and the plain-text dispatcher that gives
it precedence over the confirm-before-write flow.

bot-spec.md §7's fixed precedence for plain-text messages: (1) message is a
reply to a tracked alert DM -> acknowledgment path; (2) else sender has an
in-progress guided flow (milestone 8) awaiting free text -> guided-flow
path; (3) else sender has a pending_actions row and the text is Y/N ->
confirmation path (handlers/confirm.py's confirmation_reply); (4) else
ignore. A sender who is both PIC and worker can match (1) and (3) at once —
this ordering is what keeps the two from firing together.
"""

from __future__ import annotations

import logging

from telegram import Update
from telegram.ext import ContextTypes

from stockping.alert_events import acknowledge_alert_event
from stockping.handlers.confirm import confirmation_reply
from stockping.handlers.guided import guided_text_reply

logger = logging.getLogger(__name__)

ACK_REPLY_TEXT = "✅ Acknowledged."


async def _try_acknowledge(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """True if this message was a reply to a tracked alert DM and has been
    handled as its acknowledgment. Any reply text counts — bot-spec.md §4:
    the PIC acknowledges by replying at all, not by saying anything
    specific."""
    message = update.effective_message
    if message is None or message.reply_to_message is None:
        return False

    pool = context.bot_data["pool"]
    try:
        async with pool.connection() as conn:
            event = await acknowledge_alert_event(conn, message.reply_to_message.message_id)
    except Exception:
        logger.exception("alert-ack failed telegram_message_id=%s", message.reply_to_message.message_id)
        return False

    if event is None:
        return False

    logger.info("alert acknowledged alert_event_id=%s item_id=%s type=%s", event.id, event.item_id, event.type)
    await message.reply_text(ACK_REPLY_TEXT)
    return True


async def plain_text_reply(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if await _try_acknowledge(update, context):
        return
    if await guided_text_reply(update, context):
        return
    await confirmation_reply(update, context)
