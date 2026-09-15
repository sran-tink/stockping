"""Tests for the pure reply-building logic in stockping.handlers.basic.

These don't touch the DB or Telegram — build_start_reply/build_help_text
take plain values in and return plain strings, so they're testable in
isolation from python-telegram-bot's Update/Context machinery.
"""

from __future__ import annotations

from stockping.handlers.basic import build_help_text, build_start_reply
from stockping.workers import Worker


def test_start_reply_for_unregistered_sender_includes_their_id():
    reply = build_start_reply(None, 42424242)
    assert "not registered" in reply.lower()
    assert "42424242" in reply


def test_start_reply_for_registered_worker_greets_by_name():
    worker = Worker(id=1, telegram_id=1, name="Ali", role="worker", is_active=True)
    reply = build_start_reply(worker, 1)
    assert "Ali" in reply
    assert "worker" in reply.lower()


def test_start_reply_for_pic_labels_role_as_pic():
    pic = Worker(id=2, telegram_id=2, name="Sam", role="pic", is_active=True)
    reply = build_start_reply(pic, 2)
    assert "PIC" in reply


def test_help_text_is_role_aware():
    assert build_help_text("pic") != build_help_text("worker")
