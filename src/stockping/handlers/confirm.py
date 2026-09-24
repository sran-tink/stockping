"""The CallbackQueryHandler behind every inline Yes/No/pick button
(bot-spec.md §4a), plus the relocated plain-text Y/N fallback
(bot-spec.md §7 branch 2 — `confirmation_reply`, formerly hardcoded to
`/use` in handlers/ledger.py, now dispatch-table driven so it works for
every action type).

This module imports each command module's apply_* functions —
ledger.py/reports.py/pic.py must never import anything from here, or the
import graph cycles. Everything these handlers need beyond the apply
functions (keyboards, staging helpers) lives in handlers/keyboards.py,
which both sides can import safely.
"""

from __future__ import annotations

import logging
from decimal import Decimal

from telegram import Update
from telegram.ext import ContextTypes

from stockping.handlers.common import DB_ERROR_TEXT
from stockping.handlers.keyboards import CONFIRM_NO_DATA, CONFIRM_YES_DATA, PICK_DATA_PREFIX, build_confirm_keyboard
from stockping.handlers.ledger import (
    RESTOCK_CANCELLED_TEXT,
    USE_CANCELLED_TEXT,
    apply_restock,
    apply_use,
    build_restock_stage_prompt,
    build_use_stage_prompt,
)
from stockping.handlers.pic import (
    ADDITEM_CANCELLED_TEXT,
    ADDUSER_CANCELLED_TEXT,
    COUNT_CANCELLED_TEXT,
    SETTHRESHOLD_CANCELLED_TEXT,
    apply_additem,
    apply_adduser,
    apply_count,
    apply_setthreshold,
    build_count_stage_prompt,
    build_setthreshold_stage_prompt,
)
from stockping.handlers.reports import (
    REPORT_CANCELLED_TEXT,
    REQUEST_CANCELLED_TEXT,
    apply_report,
    apply_request,
    build_report_stage_prompt,
    build_request_stage_prompt,
)
from stockping.items import resolve_item
from stockping.pending_actions import claim_pending_action, get_pending_action, upsert_pending_action
from stockping.workers import Worker

logger = logging.getLogger(__name__)

EXPIRED_TEXT = "This confirmation has expired or was already used."
NOT_REGISTERED_CALLBACK_TEXT = "You're not registered."
ITEM_GONE_TEXT = "⚠️ That item is no longer available."

# bot-spec.md §7: only a bare Y or N (case-insensitive) is the plain-text
# confirmation path — anything else falls through to "ignore".
_CONFIRM_YES = "Y"
_CONFIRM_NO = "N"

_APPLY_FNS = {
    "use": apply_use,
    "restock": apply_restock,
    "request": apply_request,
    "report": apply_report,
    "additem": apply_additem,
    "setthreshold": apply_setthreshold,
    "adduser": apply_adduser,
    "count": apply_count,
}

_CANCELLED_TEXT_BY_ACTION = {
    "use": USE_CANCELLED_TEXT,
    "restock": RESTOCK_CANCELLED_TEXT,
    "request": REQUEST_CANCELLED_TEXT,
    "report": REPORT_CANCELLED_TEXT,
    "additem": ADDITEM_CANCELLED_TEXT,
    "setthreshold": SETTHRESHOLD_CANCELLED_TEXT,
    "adduser": ADDUSER_CANCELLED_TEXT,
    "count": COUNT_CANCELLED_TEXT,
}


async def _apply_and_reply(conn, *, bot, worker: Worker, pending) -> str:
    apply_fn = _APPLY_FNS.get(pending.action_type)
    if apply_fn is None:
        logger.error("no apply function for action_type=%s", pending.action_type)
        return DB_ERROR_TEXT
    return await apply_fn(conn, bot=bot, worker=worker, payload=pending.payload)


def _build_resume_prompt(resume_action_type: str, item, resume_payload: dict) -> str | None:
    """The Yes/No prompt for the action a picker tap resumes into — reuses
    each home module's existing pure build_*_stage_prompt helper."""
    if resume_action_type == "use":
        qty = Decimal(resume_payload["qty"])
        return build_use_stage_prompt(item, qty, item.current_qty - qty)
    if resume_action_type == "restock":
        qty = Decimal(resume_payload["qty"])
        return build_restock_stage_prompt(item, qty, item.current_qty + qty)
    if resume_action_type == "request":
        return build_request_stage_prompt(item, Decimal(resume_payload["qty"]))
    if resume_action_type == "report":
        return build_report_stage_prompt(item, Decimal(resume_payload["qty"]), resume_payload["type"])
    if resume_action_type == "setthreshold":
        threshold_str = resume_payload["threshold"]
        return build_setthreshold_stage_prompt(item, Decimal(threshold_str) if threshold_str is not None else None)
    if resume_action_type == "count":
        return build_count_stage_prompt(item, Decimal(resume_payload["actual_qty"]))
    return None


async def _resolve_pick(conn, *, telegram_id: int, prompt_message_id: int, index: int) -> str | None:
    """Resolve a tapped candidate into the resumed action's Yes/No confirm
    prompt, re-staging the pending_actions row in place (same message,
    refreshed TTL). Returns the new prompt text, or None if the pick_item
    row is gone/expired/mismatched, the index is out of range, or the
    picked item no longer resolves (e.g. deactivated in the last 2
    minutes) — in every None case the caller shows a plain error instead.
    """
    pending = await get_pending_action(conn, telegram_id)
    if pending is None or pending.action_type != "pick_item" or pending.prompt_message_id != prompt_message_id:
        return None

    candidates = pending.payload["candidates"]
    if index < 0 or index >= len(candidates):
        return None
    code = candidates[index]

    match = await resolve_item(conn, code)
    if match.item is None:
        return None
    item = match.item

    resume_action_type = pending.payload["resume_action_type"]
    resume_payload = dict(pending.payload["resume_payload"])
    resume_payload["item_id"] = item.id
    resume_payload["item_code"] = item.code

    prompt = _build_resume_prompt(resume_action_type, item, resume_payload)
    if prompt is None:
        return None

    await upsert_pending_action(
        conn, telegram_id=telegram_id, action_type=resume_action_type, payload=resume_payload,
        prompt=prompt, prompt_message_id=prompt_message_id,
    )
    return prompt


async def confirm_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    worker: Worker | None = context.user_data.get("worker")
    data = query.data or ""

    if worker is None:
        # registration_gate (handlers/basic.py) should already have
        # stopped this — defense in depth costs nothing.
        await query.answer(NOT_REGISTERED_CALLBACK_TEXT, show_alert=True)
        return

    pool = context.bot_data["pool"]
    async with pool.connection() as conn:
        if data.startswith(PICK_DATA_PREFIX):
            try:
                index = int(data[len(PICK_DATA_PREFIX):])
            except ValueError:
                await query.answer()
                return

            prompt = await _resolve_pick(
                conn, telegram_id=worker.telegram_id, prompt_message_id=query.message.message_id, index=index
            )
            await query.answer()
            if prompt is None:
                await query.edit_message_text(ITEM_GONE_TEXT)
                return
            await query.edit_message_text(prompt, reply_markup=build_confirm_keyboard())
            return

        if data not in (CONFIRM_YES_DATA, CONFIRM_NO_DATA):
            await query.answer()
            return

        pending = await claim_pending_action(conn, worker.telegram_id, prompt_message_id=query.message.message_id)
        if pending is None:
            # Toast only — never edit the message here. On a fast double-tap
            # the first tap has already replaced this message with the
            # "✅ Recorded…" result; overwriting that with "expired" would
            # make a successful write look like a failure and invite a
            # duplicate re-entry.
            await query.answer(EXPIRED_TEXT)
            return

        if data == CONFIRM_NO_DATA:
            await query.answer()
            await query.edit_message_text(_CANCELLED_TEXT_BY_ACTION.get(pending.action_type, "Cancelled."))
            return

        try:
            reply_text = await _apply_and_reply(conn, bot=context.bot, worker=worker, pending=pending)
        except Exception:
            logger.exception("apply failed telegram_id=%s action_type=%s", worker.telegram_id, pending.action_type)
            await query.answer()
            await query.edit_message_text(DB_ERROR_TEXT)
            return

    await query.answer()
    await query.edit_message_text(reply_text)


# ── plain-text Y/N fallback (bot-spec.md §7 branch 2) ────────────────────


async def confirmation_reply(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Plain-text Y/N handler — kept working as a fallback alongside the
    inline buttons above. A pending `pick_item` row has no Y/N meaning (it
    needs a candidate tap), so it's left untouched here rather than
    claimed and discarded.
    """
    message = update.effective_message
    if message is None or not message.text:
        return
    text = message.text.strip().upper()
    if text not in (_CONFIRM_YES, _CONFIRM_NO):
        return

    worker: Worker | None = context.user_data.get("worker")
    if worker is None:
        return

    pool = context.bot_data["pool"]
    try:
        async with pool.connection() as conn:
            peek = await get_pending_action(conn, worker.telegram_id)
            if peek is None or peek.action_type in ("pick_item", "guided"):
                return

            pending = await claim_pending_action(conn, worker.telegram_id)
            if pending is None:
                return

            if text == _CONFIRM_NO:
                await message.reply_text(_CANCELLED_TEXT_BY_ACTION.get(pending.action_type, "Cancelled."))
                return

            reply_text = await _apply_and_reply(conn, bot=context.bot, worker=worker, pending=pending)
    except Exception:
        logger.exception("confirmation-reply failed telegram_id=%s", worker.telegram_id)
        await message.reply_text(DB_ERROR_TEXT)
        return

    await message.reply_text(reply_text)
