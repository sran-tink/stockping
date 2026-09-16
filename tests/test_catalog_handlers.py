"""Tests for the pure formatting logic in stockping.handlers.catalog.

Same split as tests/test_ledger_handlers.py — no DB, no Telegram.
"""

from __future__ import annotations

from decimal import Decimal

from stockping.handlers.catalog import MAX_LIST_ITEMS, build_list_reply
from stockping.items import Item

OIL = Item(
    id=1, code="cutting_oil", name="Cutting Oil", unit="litre",
    current_qty=Decimal("8"), reorder_threshold=Decimal("10"), is_active=True,
)
GLOVE = Item(
    id=2, code="safety_glove", name="Safety Glove", unit="pcs",
    current_qty=Decimal("45"), reorder_threshold=Decimal("10"), is_active=True,
)


def test_build_list_reply_marks_low_stock_items():
    reply = build_list_reply([OIL, GLOVE], None)
    assert reply == "cutting_oil — 8 litre (LOW)\nsafety_glove — 45 pcs"


def test_build_list_reply_never_marks_a_no_threshold_item_as_low():
    """reorder_threshold=None means "no low-stock alert" — even at 0 qty,
    /list must not crash comparing against None or mark it (LOW)."""
    no_threshold_item = Item(
        id=3, code="occasional_part", name="Occasional Part", unit="pcs",
        current_qty=Decimal("0"), reorder_threshold=None, is_active=True,
    )

    reply = build_list_reply([no_threshold_item], None)

    assert reply == "occasional_part — 0 pcs"


def test_build_list_reply_with_no_matches_and_a_search_term():
    reply = build_list_reply([], "zzz")
    assert reply == "❓ No items match 'zzz'."


def test_build_list_reply_with_no_items_and_no_search():
    reply = build_list_reply([], None)
    assert reply == "No items yet."


def test_build_list_reply_truncates_and_adds_a_hint_past_the_max():
    items = [
        Item(id=i, code=f"item_{i}", name=f"Item {i}", unit="pcs", current_qty=Decimal("5"), reorder_threshold=Decimal("1"), is_active=True)
        for i in range(MAX_LIST_ITEMS + 3)
    ]

    reply = build_list_reply(items, None)
    lines = reply.splitlines()

    assert len(lines) == MAX_LIST_ITEMS + 1
    assert lines[-1] == "…and 3 more. Narrow it down: /list <search>"


def test_build_list_reply_does_not_truncate_at_exactly_the_max():
    items = [
        Item(id=i, code=f"item_{i}", name=f"Item {i}", unit="pcs", current_qty=Decimal("5"), reorder_threshold=Decimal("1"), is_active=True)
        for i in range(MAX_LIST_ITEMS)
    ]

    reply = build_list_reply(items, None)

    assert len(reply.splitlines()) == MAX_LIST_ITEMS
    assert "more" not in reply
