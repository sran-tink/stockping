"""Tests for the pure parsing/formatting logic in stockping.handlers.ledger.

These don't touch the DB or Telegram — same split as
tests/test_basic_handlers.py for handlers/basic.py.
"""

from __future__ import annotations

from decimal import Decimal

from stockping.handlers.ledger import (
    build_item_not_found_reply,
    build_qty_not_numeric_reply,
    build_restock_stage_prompt,
    build_restock_success_reply,
    build_use_stage_prompt,
    build_use_success_reply,
    format_qty,
    parse_item_qty_note,
    parse_qty,
)
from stockping.items import Item

ITEM = Item(
    id=1,
    code="cutting_oil",
    name="Cutting Oil",
    unit="litre",
    current_qty=Decimal("8"),
    reorder_threshold=Decimal("10"),
    is_active=True,
)


# ── parse_item_qty_note ──────────────────────────────────────────────────


def test_parse_item_qty_note_requires_item_and_qty():
    assert parse_item_qty_note([]) is None
    assert parse_item_qty_note(["cutting_oil"]) is None


def test_parse_item_qty_note_without_note():
    assert parse_item_qty_note(["cutting_oil", "2"]) == ("cutting_oil", "2", None)


def test_parse_item_qty_note_joins_remaining_words_as_note():
    assert parse_item_qty_note(["cutting_oil", "2", "line", "A"]) == ("cutting_oil", "2", "line A")


# ── parse_qty ────────────────────────────────────────────────────────────


def test_parse_qty_accepts_plain_numbers():
    assert parse_qty("2") == Decimal("2")
    assert parse_qty("2.5") == Decimal("2.5")


def test_parse_qty_rejects_non_numeric_text():
    assert parse_qty("two") is None


def test_parse_qty_rejects_nan_and_infinity():
    assert parse_qty("nan") is None
    assert parse_qty("inf") is None
    assert parse_qty("-inf") is None


def test_parse_qty_accepts_zero_and_negative_for_caller_to_reject():
    # parse_qty only validates "is this a number" — the >0 rule is a
    # separate check in the handler, so these must not be rejected here.
    assert parse_qty("0") == Decimal("0")
    assert parse_qty("-3") == Decimal("-3")


# ── format_qty ───────────────────────────────────────────────────────────


def test_format_qty_drops_trailing_zeros_for_whole_numbers():
    assert format_qty(Decimal("8.00")) == "8"


def test_format_qty_keeps_fractional_digits():
    assert format_qty(Decimal("8.50")) == "8.5"


def test_format_qty_handles_negative_values():
    assert format_qty(Decimal("-2.00")) == "-2"


# ── reply builders ───────────────────────────────────────────────────────


def test_qty_not_numeric_reply_names_the_command():
    reply = build_qty_not_numeric_reply("use")
    assert "/use" in reply


def test_item_not_found_reply_without_suggestion_has_no_did_you_mean():
    reply = build_item_not_found_reply("cutting oyl", None, "use", "2")
    assert "cutting oyl" in reply
    assert "Did you mean" not in reply


def test_item_not_found_reply_with_suggestion_echoes_command_and_qty():
    reply = build_item_not_found_reply("cutting oyl", "cutting_oil", "use", "2")
    assert "Did you mean cutting_oil" in reply
    assert "/use cutting_oil 2" in reply


def test_use_success_reply_shows_unit_code_and_remaining_qty():
    reply = build_use_success_reply(ITEM, Decimal("2"), Decimal("6"))
    assert "2 litre cutting_oil used" in reply
    assert "Remaining: 6 litre" in reply


def test_restock_success_reply_shows_now_qty():
    reply = build_restock_success_reply(ITEM, Decimal("10"), Decimal("18"))
    assert "10 litre cutting_oil restocked" in reply
    assert "Now: 18 litre" in reply


def test_use_stage_prompt_for_overshoot_shows_before_and_after():
    reply = build_use_stage_prompt(ITEM, Decimal("10"), Decimal("-2"))
    assert "Only 8 left" in reply
    assert "8→-2" in reply


def test_use_stage_prompt_for_normal_use_shows_resulting_qty():
    reply = build_use_stage_prompt(ITEM, Decimal("2"), Decimal("6"))
    assert "Use 2 litre cutting_oil" in reply
    assert "leaving 6 litre" in reply
    assert "Only" not in reply


def test_restock_stage_prompt_shows_resulting_qty():
    reply = build_restock_stage_prompt(ITEM, Decimal("10"), Decimal("18"))
    assert "Restock 10 litre cutting_oil" in reply
    assert "bringing it to 18 litre" in reply
