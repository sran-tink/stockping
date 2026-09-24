"""Shared inline-keyboard builders and staging helpers used by every
DB-affecting command handler (ledger.py, reports.py, pic.py) and by
handlers/confirm.py.

Kept as a separate module — not folded into confirm.py — so the command
modules can stage a confirm/picker without importing confirm.py at all:
confirm.py imports each module's apply_* functions, so the reverse import
would create a cycle. See CLAUDE.md's Gotchas: one shared pattern, not
duplicated per handler.
"""

from __future__ import annotations

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from stockping.pending_actions import set_pending_action_message_id, upsert_pending_action

CONFIRM_YES_DATA = "confirm:yes"
CONFIRM_NO_DATA = "confirm:no"
PICK_DATA_PREFIX = "pick:"
ACK_DATA_PREFIX = "ack:"


def build_confirm_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("✅ Yes", callback_data=CONFIRM_YES_DATA), InlineKeyboardButton("❌ No", callback_data=CONFIRM_NO_DATA)]]
    )


def build_pick_keyboard(codes: list[str]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton(code, callback_data=f"{PICK_DATA_PREFIX}{index}")] for index, code in enumerate(codes)]
    )


def build_ack_keyboard(alert_event_id: int) -> InlineKeyboardMarkup:
    """The PIC's ✅ Acknowledge button on a damage/missing alert DM and on
    each of its escalation reminders — every copy acknowledges the same
    alert_events row (bot-spec.md §4)."""
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("✅ Acknowledge", callback_data=f"{ACK_DATA_PREFIX}{alert_event_id}")]]
    )


async def stage_and_send_confirm(conn, message, *, telegram_id: int, action_type: str, payload: dict, prompt: str) -> None:
    """Stage a pending_actions row and send its Yes/No prompt.

    Mirrors handlers/reports.py's insert_alert_event -> send_message ->
    set_alert_event_message_id sequence: the row is upserted first
    (without a message id, since Telegram hasn't returned one yet), then
    stamped once it has, so claim_pending_action's prompt_message_id match
    has something to match against.
    """
    await upsert_pending_action(conn, telegram_id=telegram_id, action_type=action_type, payload=payload, prompt=prompt)
    sent = await message.reply_text(prompt, reply_markup=build_confirm_keyboard())
    await set_pending_action_message_id(conn, telegram_id, sent.message_id)


async def stage_item_picker(
    conn, message, *, telegram_id: int, candidates: tuple[str, ...], resume_action_type: str, resume_payload: dict
) -> None:
    """Stage an action_type='pick_item' row instead of the usual
    "did you mean <code>? reply /use <code> 2" text (bot-spec.md §6): the
    worker taps a candidate instead of retyping the whole command.
    `resume_payload` is whatever of the original command's args are
    already known (qty, note, kind, ...) — everything except the item,
    which the tap fills in.
    """
    prompt = "Did you mean:\n" + "\n".join(candidates)
    payload = {
        "candidates": list(candidates),
        "resume_action_type": resume_action_type,
        "resume_payload": resume_payload,
    }
    await upsert_pending_action(conn, telegram_id=telegram_id, action_type="pick_item", payload=payload, prompt=prompt)
    sent = await message.reply_text(prompt, reply_markup=build_pick_keyboard(list(candidates)))
    await set_pending_action_message_id(conn, telegram_id, sent.message_id)
