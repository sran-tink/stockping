"""The 60-second evaluator: low-stock claim/notify + damage/missing
escalation — one scheduled job, not two (architecture.md §3, bot-spec.md
§4). Registered as a python-telegram-bot JobQueue job in __main__.py;
JobQueue runs on APScheduler under the hood, satisfying CLAUDE.md's
"APScheduler for the 60-second evaluator" while staying on the bot's own
event loop.

Message-building is kept as pure functions, no bot/DB — same split as the
command handlers.
"""

from __future__ import annotations

import logging
from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from psycopg import AsyncConnection
from telegram import Bot
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from stockping.alert_events import (
    MAX_ESCALATIONS,
    get_events_due_for_escalation,
    get_unacknowledged_after_max_escalations,
    insert_alert_event,
    record_escalation,
    set_alert_event_message_id,
)
from stockping.digest_state import get_last_digest_sent_on, set_last_digest_sent_on
from stockping.handlers.common import format_qty
from stockping.handlers.keyboards import build_ack_keyboard
from stockping.handlers.pic import build_digest_message, digest_window_for
from stockping.item_alert_state import claim_low_stock_alerts, ensure_alert_state_rows, rearm_recovered_items
from stockping.items import get_low_stock_items
from stockping.transactions import get_totals_since
from stockping.workers import Worker, get_active_pic

logger = logging.getLogger(__name__)

# KIV.md's now-settled "/digest is pull-only" decision (option b): also
# push it once a day, riding this same tick — 07:00 site-local, since a PIC
# starting their day wants it waiting, not something they remember to pull.
DIGEST_PUSH_HOUR = 7


# ── pure message builders ────────────────────────────────────────────────


def build_low_stock_message(code: str, unit: str, current_qty: Decimal, reorder_threshold: Decimal) -> str:
    return f"📉 LOW STOCK — {code}: {format_qty(current_qty)} {unit} left (threshold {format_qty(reorder_threshold)})"


def build_escalation_message(original_message: str, escalation_count: int) -> str:
    return f"🔁 Reminder ({escalation_count}/{MAX_ESCALATIONS}) — {original_message}"


# ── the two checks ───────────────────────────────────────────────────────


async def run_low_stock_check(conn: AsyncConnection, bot: Bot, pic: Worker | None) -> None:
    """Claim and notify every low-stock episode due this tick.

    Skips entirely (no claim, no cooldown burned) when there's no active
    PIC to notify, so the episode is still fresh for the first tick after
    one registers — see KIV.md's now-settled single-PIC note.
    """
    if pic is None:
        logger.warning("no active PIC registered — skipping low-stock check")
        return

    # The claim (is_armed -> false) and its alert_events row commit together
    # or not at all (data-model.md §2) — the pool is autocommit, so without
    # this block a failure between the two would disarm the episode with no
    # alert recorded, silencing it until the 4-hour re-alert. Telegram I/O
    # stays outside the transaction so a slow send never holds row locks.
    to_send = []
    async with conn.transaction():
        await ensure_alert_state_rows(conn)
        await rearm_recovered_items(conn)
        for claim in await claim_low_stock_alerts(conn):
            idempotency_key = f"low_stock:{claim.item_id}:{claim.last_sent_at.isoformat()}"
            message = build_low_stock_message(claim.code, claim.unit, claim.current_qty, claim.reorder_threshold)
            event = await insert_alert_event(
                conn, item_id=claim.item_id, type="low_stock", idempotency_key=idempotency_key, message=message
            )
            if event is None:
                logger.info(
                    "low-stock alert already recorded — skipping duplicate DM idempotency_key=%s", idempotency_key
                )
                continue
            to_send.append((claim, event))

    for claim, event in to_send:
        try:
            sent = await bot.send_message(chat_id=pic.telegram_id, text=event.message)
            await set_alert_event_message_id(conn, event.id, sent.message_id)
            logger.info("low-stock alerted item_id=%s idempotency_key=%s", claim.item_id, event.idempotency_key)
        except TelegramError:
            logger.warning(
                "PIC DM failed (e.g. PIC hasn't pressed /start) pic_telegram_id=%s idempotency_key=%s",
                pic.telegram_id, event.idempotency_key, exc_info=True,
            )
        except Exception:
            logger.exception("low-stock notify failed idempotency_key=%s", event.idempotency_key)


async def run_escalation_check(conn: AsyncConnection, bot: Bot, pic: Worker | None) -> None:
    """Re-notify unacknowledged damage/missing reports every 30 min, up to
    MAX_ESCALATIONS times — bot-spec.md §4's escalation row."""
    if pic is None:
        logger.warning("no active PIC registered — skipping escalation check")
        return

    events = await get_events_due_for_escalation(conn)
    for event in events:
        new_count = event.escalation_count + 1
        message = build_escalation_message(event.message, new_count)
        try:
            sent = await bot.send_message(
                chat_id=pic.telegram_id, text=message, reply_markup=build_ack_keyboard(event.id)
            )
        except TelegramError:
            logger.warning(
                "escalation DM failed pic_telegram_id=%s alert_event_id=%s",
                pic.telegram_id, event.id, exc_info=True,
            )
            continue
        except Exception:
            logger.exception("escalation send failed alert_event_id=%s", event.id)
            continue

        await record_escalation(conn, event.id, sent.message_id)
        logger.info("escalated alert_event_id=%s type=%s count=%s", event.id, event.type, new_count)


async def run_daily_digest_push(
    conn: AsyncConnection, bot: Bot, pic: Worker | None, site_tz: ZoneInfo, now: datetime | None = None
) -> None:
    """Push `/digest`'s content once a day, at/after DIGEST_PUSH_HOUR
    site-local — KIV.md's now-settled digest-scheduling decision. Skips
    (no state written) when there's no PIC or the DM fails, so it retries
    the next tick instead of silently marking the day as done.

    `now` defaults to the real clock; tests pass a fixed value instead of
    depending on when they happen to run.
    """
    if pic is None:
        logger.warning("no active PIC registered — skipping daily digest push")
        return

    now_local = (now or datetime.now(site_tz)).astimezone(site_tz)
    if now_local.hour < DIGEST_PUSH_HOUR:
        return

    start, end, local_date = digest_window_for(site_tz, now_local)
    last_sent_on = await get_last_digest_sent_on(conn)
    if last_sent_on == local_date:
        return

    totals = await get_totals_since(conn, start, end)
    low_items = await get_low_stock_items(conn)
    maxed_events = await get_unacknowledged_after_max_escalations(conn)
    message = build_digest_message(local_date, totals, low_items, maxed_events)

    try:
        await bot.send_message(chat_id=pic.telegram_id, text=message)
    except TelegramError:
        logger.warning("digest push DM failed pic_telegram_id=%s", pic.telegram_id, exc_info=True)
        return
    except Exception:
        logger.exception("digest push failed")
        return

    await set_last_digest_sent_on(conn, local_date)
    logger.info("daily digest pushed local_date=%s", local_date)


# ── JobQueue entry point ─────────────────────────────────────────────────


async def evaluator_tick(context: ContextTypes.DEFAULT_TYPE) -> None:
    pool = context.bot_data["pool"]
    config = context.bot_data["config"]
    bot = context.bot
    try:
        async with pool.connection() as conn:
            pic = await get_active_pic(conn)
            await run_low_stock_check(conn, bot, pic)
            await run_escalation_check(conn, bot, pic)
            await run_daily_digest_push(conn, bot, pic, config.site_tz)
    except Exception:
        logger.exception("evaluator tick failed")
