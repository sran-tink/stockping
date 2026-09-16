"""Tests for the pure parsing/formatting logic in stockping.handlers.pic.

Same split as tests/test_ledger_handlers.py and tests/test_reports_handlers.py
— no DB, no Telegram.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from stockping.alert_events import AlertEvent
from stockping.handlers.pic import (
    build_additem_reply,
    build_adduser_reply,
    build_count_reply,
    build_digest_message,
    build_low_stock_reply,
    build_setthreshold_reply,
    build_stock_reply,
    digest_window_for,
    parse_additem_args,
    parse_adduser_args,
    parse_count_args,
    parse_setthreshold_args,
    parse_threshold,
)
from stockping.items import Item
from stockping.transactions import TransactionLogEntry, TypeTotals
from stockping.workers import Worker

TZ = ZoneInfo("Asia/Kuala_Lumpur")

ITEM = Item(
    id=1, code="cutting_oil", name="Cutting Oil", unit="litre",
    current_qty=Decimal("8"), reorder_threshold=Decimal("10"), is_active=True,
)


# ── parse_additem_args ────────────────────────────────────────────────────


def test_parse_additem_args_requires_code_unit_threshold_and_name():
    assert parse_additem_args([]) is None
    assert parse_additem_args(["cutting_oil"]) is None
    assert parse_additem_args(["cutting_oil", "litre", "10"]) is None


def test_parse_additem_args_joins_remaining_words_as_name():
    parsed = parse_additem_args(["cutting_oil", "litre", "10", "Cutting", "Oil", "20W"])
    assert parsed == ("cutting_oil", "litre", "10", "Cutting Oil 20W")


# ── parse_setthreshold_args ───────────────────────────────────────────────


def test_parse_setthreshold_args_requires_item_and_qty():
    assert parse_setthreshold_args([]) is None
    assert parse_setthreshold_args(["cutting_oil"]) is None


def test_parse_setthreshold_args_returns_the_pair():
    assert parse_setthreshold_args(["cutting_oil", "5"]) == ("cutting_oil", "5")


# ── parse_threshold ────────────────────────────────────────────────────────


def test_parse_threshold_accepts_a_non_negative_number():
    assert parse_threshold("10") == Decimal("10")
    assert parse_threshold("0") == Decimal("0")


def test_parse_threshold_recognizes_no_threshold_keywords_case_insensitively():
    for keyword in ("none", "None", "NONE", "off", "-", "n/a", "na"):
        assert parse_threshold(keyword) is None


def test_parse_threshold_rejects_a_negative_number():
    from stockping.handlers.pic import _THRESHOLD_INVALID
    assert parse_threshold("-1") is _THRESHOLD_INVALID


def test_parse_threshold_rejects_garbage_text():
    from stockping.handlers.pic import _THRESHOLD_INVALID
    assert parse_threshold("abc") is _THRESHOLD_INVALID


# ── parse_adduser_args ────────────────────────────────────────────────────


def test_parse_adduser_args_requires_id_name_and_role():
    assert parse_adduser_args([]) is None
    assert parse_adduser_args(["123456789"]) is None
    assert parse_adduser_args(["123456789", "worker"]) is None


def test_parse_adduser_args_handles_a_multi_word_name():
    parsed = parse_adduser_args(["123456789", "Ali", "Bin", "Ahmad", "worker"])
    assert parsed == ("123456789", "Ali Bin Ahmad", "worker")


def test_parse_adduser_args_rejects_an_empty_name():
    assert parse_adduser_args(["123456789", "worker"]) is None


# ── parse_count_args ──────────────────────────────────────────────────────


def test_parse_count_args_requires_item_and_qty():
    assert parse_count_args([]) is None
    assert parse_count_args(["cutting_oil"]) is None


def test_parse_count_args_returns_the_pair():
    assert parse_count_args(["cutting_oil", "6"]) == ("cutting_oil", "6")


# ── digest_window_for ─────────────────────────────────────────────────────


def test_digest_window_for_covers_the_local_day():
    now = datetime(2026, 9, 15, 10, 30, tzinfo=TZ)

    start, end, local_date = digest_window_for(TZ, now)

    assert local_date == date(2026, 9, 15)
    assert start == datetime(2026, 9, 15, 0, 0, tzinfo=TZ)
    assert end == datetime(2026, 9, 16, 0, 0, tzinfo=TZ)


# ── build_low_stock_reply ─────────────────────────────────────────────────


def test_build_low_stock_reply_lists_items_with_qty_and_threshold():
    reply = build_low_stock_reply([ITEM])
    assert reply == "📉 Low stock (1):\ncutting_oil — 8 litre (threshold 10)"


def test_build_low_stock_reply_when_nothing_is_low():
    assert build_low_stock_reply([]) == "✅ No items at or below threshold."


# ── build_stock_reply ─────────────────────────────────────────────────────


def test_build_stock_reply_with_history():
    entries = [
        TransactionLogEntry(
            created_at=datetime(2026, 9, 15, 2, 0, tzinfo=ZoneInfo("UTC")),
            worker_name="Ali", type="use", qty=Decimal("2"), note=None,
        ),
        TransactionLogEntry(
            created_at=datetime(2026, 9, 15, 1, 0, tzinfo=ZoneInfo("UTC")),
            worker_name="Ali", type="restock", qty=Decimal("10"), note="delivery",
        ),
    ]

    reply = build_stock_reply(ITEM, entries, TZ)

    assert reply.startswith("cutting_oil: 8 litre (threshold 10)\nLast 2:\n")
    assert "Ali use -2" in reply
    assert 'Ali restock +10 "delivery"' in reply


def test_build_stock_reply_with_no_history():
    reply = build_stock_reply(ITEM, [], TZ)
    assert reply == "cutting_oil: 8 litre (threshold 10)\nNo transactions yet."


def test_build_stock_reply_with_no_threshold_shows_no_alert_label():
    no_threshold_item = Item(**{**ITEM.__dict__, "reorder_threshold": None})

    reply = build_stock_reply(no_threshold_item, [], TZ)

    assert reply == "cutting_oil: 8 litre (no low-stock alert)\nNo transactions yet."


def test_build_stock_reply_shows_adjustment_direction():
    entries = [
        TransactionLogEntry(
            created_at=datetime(2026, 9, 15, 3, 0, tzinfo=ZoneInfo("UTC")),
            worker_name="Sam", type="adjustment_up", qty=Decimal("2"), note=None,
        ),
        TransactionLogEntry(
            created_at=datetime(2026, 9, 15, 2, 0, tzinfo=ZoneInfo("UTC")),
            worker_name="Sam", type="adjustment_down", qty=Decimal("1"), note=None,
        ),
    ]

    reply = build_stock_reply(ITEM, entries, TZ)

    assert "Sam adjustment_up +2" in reply
    assert "Sam adjustment_down -1" in reply


# ── build_digest_message ──────────────────────────────────────────────────


def test_build_digest_message_reports_zero_for_untouched_types():
    message = build_digest_message(date(2026, 9, 15), [], [], [])

    assert message.startswith("📊 Digest for 2026-09-15\n")
    assert "Uses: 0 (qty 0)" in message
    assert "Adjustments (up): 0 (qty 0)" in message
    assert "Adjustments (down): 0 (qty 0)" in message
    assert "📉 Low stock: none" in message
    assert "Unacknowledged" not in message


def test_build_digest_message_includes_adjustment_totals_split_by_direction():
    totals = [
        TypeTotals(type="adjustment_up", count=2, qty_sum=Decimal("5")),
        TypeTotals(type="adjustment_down", count=1, qty_sum=Decimal("3")),
    ]

    message = build_digest_message(date(2026, 9, 15), totals, [], [])

    assert "Adjustments (up): 2 (qty 5)" in message
    assert "Adjustments (down): 1 (qty 3)" in message


def test_build_digest_message_includes_totals_low_stock_and_maxed_out_events():
    totals = [TypeTotals(type="use", count=3, qty_sum=Decimal("7")), TypeTotals(type="restock", count=1, qty_sum=Decimal("10"))]
    low_items = [ITEM]
    maxed = [
        AlertEvent(
            id=1, item_id=1, type="damage", idempotency_key="damage:1",
            message="⚠️ DAMAGED — vernier_caliper x1, reported by Ali",
            acknowledged_at=None, escalation_count=3, last_notified_at=None,
            telegram_message_id=None, created_at=None,
        )
    ]

    message = build_digest_message(date(2026, 9, 15), totals, low_items, maxed)

    assert "Uses: 3 (qty 7)" in message
    assert "Restocks: 1 (qty 10)" in message
    assert "📉 Low stock (1): cutting_oil" in message
    assert "⚠️ Unacknowledged after max escalations (1):" in message
    assert "- ⚠️ DAMAGED — vernier_caliper x1, reported by Ali" in message


# ── other reply builders ─────────────────────────────────────────────────


def test_build_additem_reply():
    reply = build_additem_reply(ITEM)
    assert reply == "✅ Added cutting_oil — Cutting Oil (litre), threshold 10."


def test_build_additem_reply_with_no_threshold():
    no_threshold_item = Item(**{**ITEM.__dict__, "reorder_threshold": None})
    reply = build_additem_reply(no_threshold_item)
    assert reply == "✅ Added cutting_oil — Cutting Oil (litre), no low-stock alert."


def test_build_setthreshold_reply():
    reply = build_setthreshold_reply(ITEM)
    assert reply == "✅ cutting_oil threshold set to 10 litre."


def test_build_setthreshold_reply_with_no_threshold():
    no_threshold_item = Item(**{**ITEM.__dict__, "reorder_threshold": None})
    reply = build_setthreshold_reply(no_threshold_item)
    assert reply == "✅ cutting_oil's low-stock alert is now off."


def test_build_adduser_reply():
    worker = Worker(id=1, telegram_id=123456789, name="Ali", role="worker", is_active=True)
    reply = build_adduser_reply(worker)
    assert reply == "✅ Added Ali as worker (ID 123456789)."


def test_build_count_reply_for_an_increase():
    reply = build_count_reply(ITEM, Decimal("8"), Decimal("11"))
    assert reply == "✅ Count recorded: cutting_oil was 8, now 11 litre (+3)."


def test_build_count_reply_for_a_decrease():
    reply = build_count_reply(ITEM, Decimal("8"), Decimal("5"))
    assert reply == "✅ Count recorded: cutting_oil was 8, now 5 litre (-3)."


def test_build_count_reply_when_the_count_matches():
    reply = build_count_reply(ITEM, Decimal("8"), Decimal("8"))
    assert reply == "✅ cutting_oil already matches: 8 litre. No change made."
