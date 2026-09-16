"""Handler-level tests for plain_text_reply — mocked Update/Context and
patched repo functions, no live DB or Telegram. Same approach as
tests/test_ledger_async_handlers.py.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

from stockping.alert_events import AlertEvent
from stockping.handlers import alerts
from stockping.workers import Worker


class FakePool:
    @asynccontextmanager
    async def connection(self):
        yield None


def make_message(text: str = "", reply_to_message_id: int | None = None):
    reply_to = SimpleNamespace(message_id=reply_to_message_id) if reply_to_message_id is not None else None
    return SimpleNamespace(text=text, reply_to_message=reply_to, reply_text=AsyncMock())


def make_update(message):
    return SimpleNamespace(effective_message=message)


def make_context(worker: Worker | None = None):
    return SimpleNamespace(bot_data={"pool": FakePool()}, user_data={"worker": worker} if worker else {})


PIC = Worker(id=1, telegram_id=999, name="Sam", role="pic", is_active=True)

TRACKED_EVENT = AlertEvent(
    id=5,
    item_id=1,
    type="damage",
    idempotency_key="damage:1",
    message="⚠️ DAMAGED — x1",
    acknowledged_at="2026-01-01T00:00:00Z",
    escalation_count=0,
    last_notified_at=None,
    telegram_message_id=555,
    created_at=None,
)


async def test_reply_to_a_tracked_alert_is_acknowledged_and_never_reaches_confirmation(monkeypatch):
    monkeypatch.setattr(alerts, "acknowledge_alert_event", AsyncMock(return_value=TRACKED_EVENT))
    skip_confirmation = AsyncMock(side_effect=AssertionError("must not fall through to confirmation_reply"))
    monkeypatch.setattr(alerts, "confirmation_reply", skip_confirmation)
    message = make_message("ok noted", reply_to_message_id=555)
    update = make_update(message)
    context = make_context(PIC)

    await alerts.plain_text_reply(update, context)

    message.reply_text.assert_awaited_once_with(alerts.ACK_REPLY_TEXT)
    skip_confirmation.assert_not_awaited()


async def test_reply_that_is_not_a_tracked_alert_falls_through_to_confirmation(monkeypatch):
    monkeypatch.setattr(alerts, "acknowledge_alert_event", AsyncMock(return_value=None))
    monkeypatch.setattr(alerts, "guided_text_reply", AsyncMock(return_value=False))
    confirmation = AsyncMock()
    monkeypatch.setattr(alerts, "confirmation_reply", confirmation)
    message = make_message("Y", reply_to_message_id=123456)
    update = make_update(message)
    context = make_context(PIC)

    await alerts.plain_text_reply(update, context)

    confirmation.assert_awaited_once_with(update, context)
    message.reply_text.assert_not_awaited()


async def test_plain_message_with_no_reply_never_touches_alert_events(monkeypatch):
    ack = AsyncMock(side_effect=AssertionError("must not query alert_events for a non-reply message"))
    monkeypatch.setattr(alerts, "acknowledge_alert_event", ack)
    monkeypatch.setattr(alerts, "guided_text_reply", AsyncMock(return_value=False))
    confirmation = AsyncMock()
    monkeypatch.setattr(alerts, "confirmation_reply", confirmation)
    message = make_message("Y")
    update = make_update(message)
    context = make_context(PIC)

    await alerts.plain_text_reply(update, context)

    ack.assert_not_awaited()
    confirmation.assert_awaited_once_with(update, context)


async def test_ack_lookup_db_error_falls_through_to_confirmation_instead_of_raising(monkeypatch):
    monkeypatch.setattr(alerts, "acknowledge_alert_event", AsyncMock(side_effect=RuntimeError("connection reset")))
    monkeypatch.setattr(alerts, "guided_text_reply", AsyncMock(return_value=False))
    confirmation = AsyncMock()
    monkeypatch.setattr(alerts, "confirmation_reply", confirmation)
    message = make_message("Y", reply_to_message_id=555)
    update = make_update(message)
    context = make_context(PIC)

    await alerts.plain_text_reply(update, context)  # must not raise

    confirmation.assert_awaited_once_with(update, context)
