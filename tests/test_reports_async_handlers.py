"""Handler-level tests for request_command and report_command — mocked
Update/Context/Bot and patched repo functions, no live DB or Telegram.
Same approach as tests/test_ledger_async_handlers.py.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram.error import Forbidden

from stockping.alert_events import AlertEvent
from stockping.handlers import reports
from stockping.items import Item, ItemMatch
from stockping.transactions import TransactionResult
from stockping.workers import Worker


class FakePool:
    @asynccontextmanager
    async def connection(self):
        yield None


def make_message(text: str = ""):
    return SimpleNamespace(text=text, reply_text=AsyncMock())


def make_update(message):
    return SimpleNamespace(effective_message=message)


def make_context(worker: Worker | None, args: list[str] | None = None, bot=None):
    return SimpleNamespace(
        bot_data={"pool": FakePool()},
        user_data={"worker": worker} if worker is not None else {},
        args=args or [],
        bot=bot or SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=777))),
    )


WORKER = Worker(id=1, telegram_id=111, name="Ali", role="worker", is_active=True)
PIC = Worker(id=2, telegram_id=222, name="Sam", role="pic", is_active=True)

GLOVE = Item(
    id=7,
    code="safety_glove",
    name="Safety Glove",
    unit="pcs",
    current_qty=Decimal("45"),
    reorder_threshold=Decimal("10"),
    is_active=True,
)

CALIPER = Item(
    id=8,
    code="vernier_caliper",
    name="Vernier Caliper",
    unit="pcs",
    current_qty=Decimal("5"),
    reorder_threshold=Decimal("2"),
    is_active=True,
)


def reply_text_of(message) -> str:
    message.reply_text.assert_awaited_once()
    (text,), _ = message.reply_text.call_args
    return text


def patch_notify_deps(monkeypatch, *, pic=PIC, alert_event=None, insert_alert_side_effect=None):
    monkeypatch.setattr(reports, "get_active_pic", AsyncMock(return_value=pic))
    if insert_alert_side_effect is not None:
        insert_alert = AsyncMock(side_effect=insert_alert_side_effect)
    else:
        insert_alert = AsyncMock(return_value=alert_event)
    monkeypatch.setattr(reports, "insert_alert_event", insert_alert)
    monkeypatch.setattr(reports, "set_alert_event_message_id", AsyncMock())
    return insert_alert


# ── request_command ──────────────────────────────────────────────────────


async def test_request_missing_args_shows_usage(monkeypatch):
    monkeypatch.setattr(reports, "resolve_item", AsyncMock(side_effect=AssertionError("must not hit the DB")))
    message = make_message()
    update = make_update(message)
    context = make_context(WORKER, args=["safety_glove"])

    await reports.request_command(update, context)

    assert reply_text_of(message) == reports.USAGE_REQUEST


async def test_request_non_numeric_qty(monkeypatch):
    monkeypatch.setattr(reports, "resolve_item", AsyncMock(side_effect=AssertionError("must not hit the DB")))
    message = make_message()
    update = make_update(message)
    context = make_context(WORKER, args=["safety_glove", "three"])

    await reports.request_command(update, context)

    assert reply_text_of(message) == reports.build_qty_not_numeric_reply("request")


async def test_request_zero_qty_rejected(monkeypatch):
    monkeypatch.setattr(reports, "resolve_item", AsyncMock(side_effect=AssertionError("must not hit the DB")))
    message = make_message()
    update = make_update(message)
    context = make_context(WORKER, args=["safety_glove", "0"])

    await reports.request_command(update, context)

    assert reply_text_of(message) == reports.QTY_NOT_POSITIVE_TEXT


async def test_request_item_not_found_does_not_ledger(monkeypatch):
    monkeypatch.setattr(reports, "resolve_item", AsyncMock(return_value=ItemMatch(item=None, suggestion="safety_glove")))
    insert = AsyncMock(side_effect=AssertionError("must not ledger a not-found item"))
    monkeypatch.setattr(reports, "insert_transaction", insert)
    message = make_message()
    update = make_update(message)
    context = make_context(WORKER, args=["saftey_glove", "3"])

    await reports.request_command(update, context)

    assert "Did you mean safety_glove" in reply_text_of(message)
    insert.assert_not_awaited()


async def test_request_success_ledgers_and_notifies_pic(monkeypatch):
    monkeypatch.setattr(reports, "resolve_item", AsyncMock(return_value=ItemMatch(item=GLOVE)))
    insert = AsyncMock(return_value=TransactionResult(transaction_id=42, item=GLOVE))
    monkeypatch.setattr(reports, "insert_transaction", insert)
    event = AlertEvent(
        id=1, item_id=GLOVE.id, type="request", idempotency_key="request:42", message="x",
        acknowledged_at=None, escalation_count=0, last_notified_at=None, telegram_message_id=None, created_at=None,
    )
    insert_alert = patch_notify_deps(monkeypatch, alert_event=event)
    message = make_message()
    update = make_update(message)
    context = make_context(WORKER, args=["safety_glove", "3", "for", "line", "B"])

    await reports.request_command(update, context)

    insert.assert_awaited_once_with(None, item_id=GLOVE.id, worker_id=WORKER.id, type="request", qty=Decimal("3"), note="for line B")
    insert_alert.assert_awaited_once_with(
        None, item_id=GLOVE.id, type="request", idempotency_key="request:42",
        message='📨 Request from Ali: 3 pcs safety_glove. "for line B"',
    )
    context.bot.send_message.assert_awaited_once_with(chat_id=PIC.telegram_id, text='📨 Request from Ali: 3 pcs safety_glove. "for line B"')
    reports.set_alert_event_message_id.assert_awaited_once_with(None, event.id, 777)
    assert reply_text_of(message) == "📨 Request sent to PIC: 3 pcs safety_glove."


async def test_request_with_no_active_pic_still_confirms_to_worker(monkeypatch):
    monkeypatch.setattr(reports, "resolve_item", AsyncMock(return_value=ItemMatch(item=GLOVE)))
    monkeypatch.setattr(reports, "insert_transaction", AsyncMock(return_value=TransactionResult(transaction_id=43, item=GLOVE)))
    monkeypatch.setattr(reports, "get_active_pic", AsyncMock(return_value=None))
    insert_alert = AsyncMock(side_effect=AssertionError("must not attempt to alert without a PIC"))
    monkeypatch.setattr(reports, "insert_alert_event", insert_alert)
    message = make_message()
    update = make_update(message)
    context = make_context(WORKER, args=["safety_glove", "3"])

    await reports.request_command(update, context)

    insert_alert.assert_not_awaited()
    context.bot.send_message.assert_not_awaited()
    assert reply_text_of(message) == "📨 Request sent to PIC: 3 pcs safety_glove."


async def test_request_pic_dm_forbidden_still_confirms_to_worker(monkeypatch):
    monkeypatch.setattr(reports, "resolve_item", AsyncMock(return_value=ItemMatch(item=GLOVE)))
    monkeypatch.setattr(reports, "insert_transaction", AsyncMock(return_value=TransactionResult(transaction_id=44, item=GLOVE)))
    event = AlertEvent(
        id=2, item_id=GLOVE.id, type="request", idempotency_key="request:44", message="x",
        acknowledged_at=None, escalation_count=0, last_notified_at=None, telegram_message_id=None, created_at=None,
    )
    patch_notify_deps(monkeypatch, alert_event=event)
    message = make_message()
    update = make_update(message)
    bot = SimpleNamespace(send_message=AsyncMock(side_effect=Forbidden("bot was blocked by the user")))
    context = make_context(WORKER, args=["safety_glove", "3"], bot=bot)

    await reports.request_command(update, context)  # must not raise

    reports.set_alert_event_message_id.assert_not_awaited()
    assert reply_text_of(message) == "📨 Request sent to PIC: 3 pcs safety_glove."


async def test_request_duplicate_idempotency_key_skips_dm(monkeypatch):
    monkeypatch.setattr(reports, "resolve_item", AsyncMock(return_value=ItemMatch(item=GLOVE)))
    monkeypatch.setattr(reports, "insert_transaction", AsyncMock(return_value=TransactionResult(transaction_id=45, item=GLOVE)))
    patch_notify_deps(monkeypatch, alert_event=None)  # None == idempotency key already existed
    message = make_message()
    update = make_update(message)
    context = make_context(WORKER, args=["safety_glove", "3"])

    await reports.request_command(update, context)

    context.bot.send_message.assert_not_awaited()
    assert reply_text_of(message) == "📨 Request sent to PIC: 3 pcs safety_glove."


async def test_request_db_error_replies_generic_message_and_does_not_raise(monkeypatch):
    monkeypatch.setattr(reports, "resolve_item", AsyncMock(side_effect=RuntimeError("connection reset")))
    message = make_message()
    update = make_update(message)
    context = make_context(WORKER, args=["safety_glove", "3"])

    await reports.request_command(update, context)  # must not raise

    assert reply_text_of(message) == reports.DB_ERROR_TEXT


# ── report_command ───────────────────────────────────────────────────────


async def test_report_missing_args_shows_usage(monkeypatch):
    monkeypatch.setattr(reports, "resolve_item", AsyncMock(side_effect=AssertionError("must not hit the DB")))
    message = make_message()
    update = make_update(message)
    context = make_context(WORKER, args=["damaged", "vernier_caliper"])

    await reports.report_command(update, context)

    assert reply_text_of(message) == reports.USAGE_REPORT


async def test_report_unknown_kind_shows_usage(monkeypatch):
    monkeypatch.setattr(reports, "resolve_item", AsyncMock(side_effect=AssertionError("must not hit the DB")))
    message = make_message()
    update = make_update(message)
    context = make_context(WORKER, args=["lost", "vernier_caliper", "1"])

    await reports.report_command(update, context)

    assert reply_text_of(message) == reports.USAGE_REPORT


async def test_report_damage_success_ledgers_with_damage_type_and_notifies_pic(monkeypatch):
    monkeypatch.setattr(reports, "resolve_item", AsyncMock(return_value=ItemMatch(item=CALIPER)))
    insert = AsyncMock(return_value=TransactionResult(transaction_id=51, item=CALIPER))
    monkeypatch.setattr(reports, "insert_transaction", insert)
    event = AlertEvent(
        id=3, item_id=CALIPER.id, type="damage", idempotency_key="damage:51", message="x",
        acknowledged_at=None, escalation_count=0, last_notified_at=None, telegram_message_id=None, created_at=None,
    )
    insert_alert = patch_notify_deps(monkeypatch, alert_event=event)
    message = make_message()
    update = make_update(message)
    context = make_context(WORKER, args=["damaged", "vernier_caliper", "1", "dropped", "and", "bent"])

    await reports.report_command(update, context)

    insert.assert_awaited_once_with(None, item_id=CALIPER.id, worker_id=WORKER.id, type="damage", qty=Decimal("1"), note="dropped and bent")
    insert_alert.assert_awaited_once_with(
        None, item_id=CALIPER.id, type="damage", idempotency_key="damage:51",
        message='⚠️ DAMAGED — vernier_caliper x1, reported by Ali: "dropped and bent"',
    )
    assert reply_text_of(message) == "🛠️ Recorded: 1 pcs vernier_caliper damaged. PIC notified."


async def test_report_missing_success_ledgers_with_missing_type(monkeypatch):
    monkeypatch.setattr(reports, "resolve_item", AsyncMock(return_value=ItemMatch(item=CALIPER)))
    insert = AsyncMock(return_value=TransactionResult(transaction_id=52, item=CALIPER))
    monkeypatch.setattr(reports, "insert_transaction", insert)
    event = AlertEvent(
        id=4, item_id=CALIPER.id, type="missing", idempotency_key="missing:52", message="x",
        acknowledged_at=None, escalation_count=0, last_notified_at=None, telegram_message_id=None, created_at=None,
    )
    patch_notify_deps(monkeypatch, alert_event=event)
    message = make_message()
    update = make_update(message)
    context = make_context(WORKER, args=["missing", "vernier_caliper", "2"])

    await reports.report_command(update, context)

    insert.assert_awaited_once_with(None, item_id=CALIPER.id, worker_id=WORKER.id, type="missing", qty=Decimal("2"), note=None)
    assert reply_text_of(message) == "🛠️ Recorded: 2 pcs vernier_caliper missing. PIC notified."


async def test_report_item_not_found_does_not_ledger(monkeypatch):
    monkeypatch.setattr(reports, "resolve_item", AsyncMock(return_value=ItemMatch(item=None, suggestion=None)))
    insert = AsyncMock(side_effect=AssertionError("must not ledger a not-found item"))
    monkeypatch.setattr(reports, "insert_transaction", insert)
    message = make_message()
    update = make_update(message)
    context = make_context(WORKER, args=["damaged", "nonexistent_item", "1"])

    await reports.report_command(update, context)

    assert "No item 'nonexistent_item'" in reply_text_of(message)
    insert.assert_not_awaited()


async def test_report_db_error_replies_generic_message_and_does_not_raise(monkeypatch):
    monkeypatch.setattr(reports, "resolve_item", AsyncMock(side_effect=RuntimeError("connection reset")))
    message = make_message()
    update = make_update(message)
    context = make_context(WORKER, args=["damaged", "vernier_caliper", "1"])

    await reports.report_command(update, context)  # must not raise

    assert reply_text_of(message) == reports.DB_ERROR_TEXT
