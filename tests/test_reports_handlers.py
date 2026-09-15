"""Tests for the pure parsing/formatting logic in stockping.handlers.reports.

Same split as tests/test_ledger_handlers.py — no DB, no Telegram.
"""

from __future__ import annotations

from decimal import Decimal

from stockping.handlers.reports import (
    build_report_pic_message,
    build_report_worker_reply,
    build_request_pic_message,
    build_request_worker_reply,
    parse_report_args,
    parse_report_kind,
)
from stockping.items import Item

ITEM = Item(
    id=1,
    code="vernier_caliper",
    name="Vernier Caliper",
    unit="pcs",
    current_qty=Decimal("5"),
    reorder_threshold=Decimal("2"),
    is_active=True,
)

GLOVE = Item(
    id=2,
    code="safety_glove",
    name="Safety Glove",
    unit="pcs",
    current_qty=Decimal("45"),
    reorder_threshold=Decimal("10"),
    is_active=True,
)


# ── parse_report_args ─────────────────────────────────────────────────────


def test_parse_report_args_requires_kind_item_and_qty():
    assert parse_report_args([]) is None
    assert parse_report_args(["damaged"]) is None
    assert parse_report_args(["damaged", "vernier_caliper"]) is None


def test_parse_report_args_without_note():
    assert parse_report_args(["damaged", "vernier_caliper", "1"]) == ("damaged", "vernier_caliper", "1", None)


def test_parse_report_args_joins_remaining_words_as_note():
    assert parse_report_args(["damaged", "vernier_caliper", "1", "dropped", "it"]) == (
        "damaged", "vernier_caliper", "1", "dropped it",
    )


# ── parse_report_kind ──────────────────────────────────────────────────────


def test_parse_report_kind_accepts_damaged_and_damage():
    assert parse_report_kind("damaged") == "damage"
    assert parse_report_kind("damage") == "damage"
    assert parse_report_kind("DAMAGED") == "damage"


def test_parse_report_kind_accepts_missing():
    assert parse_report_kind("missing") == "missing"
    assert parse_report_kind("Missing") == "missing"


def test_parse_report_kind_rejects_unknown_word():
    assert parse_report_kind("lost") is None
    assert parse_report_kind("") is None


# ── /request reply builders ────────────────────────────────────────────────


def test_request_worker_reply_names_item_and_qty():
    reply = build_request_worker_reply(GLOVE, Decimal("3"))
    assert reply == "📨 Request sent to PIC: 3 pcs safety_glove."


def test_request_pic_message_without_note():
    message = build_request_pic_message("Ali", GLOVE, Decimal("3"), None)
    assert message == "📨 Request from Ali: 3 pcs safety_glove."


def test_request_pic_message_with_note_appends_quoted_text():
    message = build_request_pic_message("Ali", GLOVE, Decimal("3"), "for line B")
    assert message == '📨 Request from Ali: 3 pcs safety_glove. "for line B"'


# ── /report reply builders ─────────────────────────────────────────────────


def test_report_worker_reply_for_damage():
    reply = build_report_worker_reply(ITEM, Decimal("1"), "damage")
    assert reply == "🛠️ Recorded: 1 pcs vernier_caliper damaged. PIC notified."


def test_report_worker_reply_for_missing():
    reply = build_report_worker_reply(ITEM, Decimal("2"), "missing")
    assert reply == "🛠️ Recorded: 2 pcs vernier_caliper missing. PIC notified."


def test_report_pic_message_damage_without_note():
    message = build_report_pic_message("damage", ITEM, Decimal("1"), "Ali", None)
    assert message == "⚠️ DAMAGED — vernier_caliper x1, reported by Ali"


def test_report_pic_message_damage_with_note():
    message = build_report_pic_message("damage", ITEM, Decimal("1"), "Ali", "dropped and bent")
    assert message == '⚠️ DAMAGED — vernier_caliper x1, reported by Ali: "dropped and bent"'


def test_report_pic_message_missing_uses_missing_label():
    message = build_report_pic_message("missing", ITEM, Decimal("2"), "Ali", None)
    assert message == "⚠️ MISSING — vernier_caliper x2, reported by Ali"
