"""Tests for stockping.evaluator — see CLAUDE.md's Testing section.

Pure message builders get plain unit tests; run_low_stock_check and
run_escalation_check are exercised against real Postgres (the claim/re-arm
queries and escalation-cap logic are the whole point) with a mocked bot
(AsyncMock send_message) standing in for Telegram, same split as
tests/test_reports_async_handlers.py.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

from stockping.evaluator import (
    build_escalation_message,
    build_low_stock_message,
    run_daily_digest_push,
    run_escalation_check,
    run_low_stock_check,
)
from stockping.alert_events import insert_alert_event
from stockping.digest_state import get_last_digest_sent_on, set_last_digest_sent_on
from stockping.transactions import insert_transaction
from stockping.workers import Worker

TZ = ZoneInfo("Asia/Kuala_Lumpur")

PIC = Worker(id=1, telegram_id=999, name="Sam", role="pic", is_active=True)


def make_bot(message_id: int = 555):
    return SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=message_id)))


async def _insert_worker(conn, telegram_id=111, name="Ali", role="worker") -> int:
    async with conn.cursor() as cur:
        await cur.execute(
            "INSERT INTO workers (telegram_id, name, role) VALUES (%s, %s, %s) RETURNING id",
            (telegram_id, name, role),
        )
        row = await cur.fetchone()
    return row["id"]


async def _insert_item(conn, code="cutting_oil", current_qty=Decimal("8"), reorder_threshold=Decimal("10")) -> int:
    async with conn.cursor() as cur:
        await cur.execute(
            """
            INSERT INTO items (code, name, unit, current_qty, reorder_threshold)
            VALUES (%s, %s, %s, %s, %s) RETURNING id
            """,
            (code, code.title(), "litre", current_qty, reorder_threshold),
        )
        row = await cur.fetchone()
    return row["id"]


# ── pure message builders ────────────────────────────────────────────────


def test_build_low_stock_message_matches_bot_spec_format():
    message = build_low_stock_message("cutting_oil", "litre", Decimal("8"), Decimal("10"))
    assert message == "📉 LOW STOCK — cutting_oil: 8 litre left (threshold 10)"


def test_build_escalation_message_wraps_the_original_with_a_count():
    message = build_escalation_message("⚠️ DAMAGED — vernier_caliper x1, reported by Ali", 1)
    assert message == "🔁 Reminder (1/3) — ⚠️ DAMAGED — vernier_caliper x1, reported by Ali"


# ── run_low_stock_check ──────────────────────────────────────────────────


async def test_run_low_stock_check_notifies_pic_and_records_the_alert(conn):
    item_id = await _insert_item(conn, code="cutting_oil", current_qty=Decimal("8"), reorder_threshold=Decimal("10"))
    bot = make_bot(message_id=777)

    await run_low_stock_check(conn, bot, PIC)

    bot.send_message.assert_awaited_once()
    kwargs = bot.send_message.call_args.kwargs
    assert kwargs["chat_id"] == PIC.telegram_id
    assert kwargs["text"] == "📉 LOW STOCK — cutting_oil: 8 litre left (threshold 10)"

    async with conn.cursor() as cur:
        await cur.execute("SELECT type, item_id, telegram_message_id FROM alert_events WHERE item_id = %s", (item_id,))
        row = await cur.fetchone()
    assert row["type"] == "low_stock"
    assert row["telegram_message_id"] == 777


async def test_run_low_stock_check_skips_items_above_threshold(conn):
    await _insert_item(conn, current_qty=Decimal("20"), reorder_threshold=Decimal("10"))
    bot = make_bot()

    await run_low_stock_check(conn, bot, PIC)

    bot.send_message.assert_not_awaited()


async def test_run_low_stock_check_does_not_reclaim_within_cooldown(conn):
    await _insert_item(conn, current_qty=Decimal("8"), reorder_threshold=Decimal("10"))
    bot = make_bot()

    await run_low_stock_check(conn, bot, PIC)
    await run_low_stock_check(conn, bot, PIC)

    bot.send_message.assert_awaited_once()


async def test_run_low_stock_check_realerts_after_recovery_and_relapse(conn):
    worker_id = await _insert_worker(conn)
    item_id = await _insert_item(conn, current_qty=Decimal("8"), reorder_threshold=Decimal("10"))
    bot = make_bot()
    await run_low_stock_check(conn, bot, PIC)  # first episode

    await insert_transaction(conn, item_id=item_id, worker_id=worker_id, type="restock", qty=Decimal("20"), note=None)
    await run_low_stock_check(conn, bot, PIC)  # recovers, re-arms, no new claim
    await insert_transaction(conn, item_id=item_id, worker_id=worker_id, type="use", qty=Decimal("25"), note=None)
    await run_low_stock_check(conn, bot, PIC)  # low again -> new episode

    assert bot.send_message.await_count == 2


async def test_run_low_stock_check_does_nothing_without_an_active_pic(conn):
    item_id = await _insert_item(conn, current_qty=Decimal("8"), reorder_threshold=Decimal("10"))
    bot = make_bot()

    await run_low_stock_check(conn, bot, None)

    bot.send_message.assert_not_awaited()
    async with conn.cursor() as cur:
        await cur.execute("SELECT count(*) AS n FROM item_alert_state WHERE item_id = %s", (item_id,))
        row = await cur.fetchone()
    assert row["n"] == 0  # not even claimed, so a PIC registered later still sees the episode


async def test_run_low_stock_check_rolls_back_the_claim_if_the_alert_row_fails(conn, monkeypatch):
    """Regression test for audit C5: the claim (is_armed -> false) and its
    alert_events row must commit together. If the insert fails, the claim
    must be undone, so the next tick alerts instead of the episode staying
    silently disarmed until the 4-hour re-alert."""
    import stockping.evaluator as evaluator_module

    item_id = await _insert_item(conn, current_qty=Decimal("8"), reorder_threshold=Decimal("10"))
    monkeypatch.setattr(evaluator_module, "insert_alert_event", AsyncMock(side_effect=RuntimeError("db hiccup")))
    bot = make_bot()

    try:
        await run_low_stock_check(conn, bot, PIC)
    except RuntimeError:
        pass  # evaluator_tick's outer handler logs this in production

    bot.send_message.assert_not_awaited()
    async with conn.cursor() as cur:
        await cur.execute("SELECT is_armed, last_sent_at FROM item_alert_state WHERE item_id = %s", (item_id,))
        state = await cur.fetchone()
    # ensure_alert_state_rows ran inside the same rolled-back transaction,
    # so the row doesn't exist at all — and certainly isn't disarmed.
    assert state is None or (state["is_armed"] is True and state["last_sent_at"] is None)

    monkeypatch.undo()
    await run_low_stock_check(conn, bot, PIC)  # next tick: alerts normally
    bot.send_message.assert_awaited_once()


async def test_run_low_stock_check_send_failure_keeps_the_alert_row(conn):
    """The DM is sent after the transaction commits: a Telegram failure
    leaves the claim + alert row recorded (no double alert next tick)."""
    from telegram.error import Forbidden

    await _insert_item(conn, current_qty=Decimal("8"), reorder_threshold=Decimal("10"))
    bot = SimpleNamespace(send_message=AsyncMock(side_effect=Forbidden("bot was blocked")))

    await run_low_stock_check(conn, bot, PIC)  # must not raise

    async with conn.cursor() as cur:
        await cur.execute("SELECT count(*) AS n, max(telegram_message_id) AS mid FROM alert_events WHERE type = 'low_stock'")
        row = await cur.fetchone()
    assert row["n"] == 1
    assert row["mid"] is None


# ── run_escalation_check ─────────────────────────────────────────────────


async def test_run_escalation_check_resends_and_increments_the_count(conn):
    item_id = await _insert_item(conn)
    event = await insert_alert_event(
        conn, item_id=item_id, type="damage", idempotency_key="damage:1", message="⚠️ DAMAGED — x1"
    )
    await conn.execute(
        "UPDATE alert_events SET last_notified_at = now() - interval '35 minutes' WHERE id = %s", (event.id,)
    )
    bot = make_bot(message_id=42)

    await run_escalation_check(conn, bot, PIC)

    bot.send_message.assert_awaited_once()
    kwargs = bot.send_message.call_args.kwargs
    assert kwargs["chat_id"] == PIC.telegram_id
    assert kwargs["text"] == "🔁 Reminder (1/3) — ⚠️ DAMAGED — x1"
    # Each reminder carries the same alert's Acknowledge button (audit C1):
    # tapping it on any copy acknowledges this one row.
    buttons = [b.callback_data for row in kwargs["reply_markup"].inline_keyboard for b in row]
    assert buttons == [f"ack:{event.id}"]

    async with conn.cursor() as cur:
        await cur.execute(
            "SELECT escalation_count, telegram_message_id FROM alert_events WHERE id = %s", (event.id,)
        )
        row = await cur.fetchone()
    assert row["escalation_count"] == 1
    assert row["telegram_message_id"] == 42


async def test_run_escalation_check_skips_fresh_alerts(conn):
    item_id = await _insert_item(conn)
    await insert_alert_event(conn, item_id=item_id, type="damage", idempotency_key="damage:2", message="m")
    bot = make_bot()

    await run_escalation_check(conn, bot, PIC)

    bot.send_message.assert_not_awaited()


async def test_run_escalation_check_stops_after_max_escalations(conn):
    item_id = await _insert_item(conn)
    event = await insert_alert_event(conn, item_id=item_id, type="damage", idempotency_key="damage:3", message="m")
    await conn.execute(
        "UPDATE alert_events SET last_notified_at = now() - interval '35 minutes', escalation_count = 3 WHERE id = %s",
        (event.id,),
    )
    bot = make_bot()

    await run_escalation_check(conn, bot, PIC)

    bot.send_message.assert_not_awaited()


async def test_run_escalation_check_does_nothing_without_an_active_pic(conn):
    item_id = await _insert_item(conn)
    event = await insert_alert_event(conn, item_id=item_id, type="damage", idempotency_key="damage:4", message="m")
    await conn.execute(
        "UPDATE alert_events SET last_notified_at = now() - interval '35 minutes' WHERE id = %s", (event.id,)
    )
    bot = make_bot()

    await run_escalation_check(conn, bot, None)

    bot.send_message.assert_not_awaited()
    async with conn.cursor() as cur:
        await cur.execute("SELECT escalation_count FROM alert_events WHERE id = %s", (event.id,))
        row = await cur.fetchone()
    assert row["escalation_count"] == 0


# ── run_daily_digest_push ────────────────────────────────────────────────


MORNING = datetime(2026, 9, 15, 8, 0, tzinfo=TZ)
BEFORE_PUSH_HOUR = datetime(2026, 9, 15, 6, 0, tzinfo=TZ)


async def test_run_daily_digest_push_sends_and_records_the_date(conn):
    bot = make_bot(message_id=321)

    await run_daily_digest_push(conn, bot, PIC, TZ, now=MORNING)

    bot.send_message.assert_awaited_once()
    kwargs = bot.send_message.call_args.kwargs
    assert kwargs["chat_id"] == PIC.telegram_id
    assert kwargs["text"].startswith("📊 Digest for 2026-09-15")
    assert await get_last_digest_sent_on(conn) == date(2026, 9, 15)


async def test_run_daily_digest_push_does_nothing_before_the_push_hour(conn):
    bot = make_bot()

    await run_daily_digest_push(conn, bot, PIC, TZ, now=BEFORE_PUSH_HOUR)

    bot.send_message.assert_not_awaited()
    assert await get_last_digest_sent_on(conn) is None


async def test_run_daily_digest_push_does_not_resend_the_same_day(conn):
    await set_last_digest_sent_on(conn, date(2026, 9, 15))
    bot = make_bot()

    await run_daily_digest_push(conn, bot, PIC, TZ, now=MORNING)

    bot.send_message.assert_not_awaited()


async def test_run_daily_digest_push_sends_again_on_a_new_day(conn):
    await set_last_digest_sent_on(conn, date(2026, 9, 14))
    bot = make_bot()

    await run_daily_digest_push(conn, bot, PIC, TZ, now=MORNING)

    bot.send_message.assert_awaited_once()
    assert await get_last_digest_sent_on(conn) == date(2026, 9, 15)


async def test_run_daily_digest_push_does_nothing_without_an_active_pic(conn):
    bot = make_bot()

    await run_daily_digest_push(conn, bot, None, TZ, now=MORNING)

    bot.send_message.assert_not_awaited()
    assert await get_last_digest_sent_on(conn) is None


async def test_run_daily_digest_push_retries_next_tick_if_the_dm_fails(conn):
    from telegram.error import Forbidden

    bot = SimpleNamespace(send_message=AsyncMock(side_effect=Forbidden("bot was blocked")))

    await run_daily_digest_push(conn, bot, PIC, TZ, now=MORNING)

    assert await get_last_digest_sent_on(conn) is None
