"""Handler-level tests for ack_callback (the PIC's ✅ Acknowledge button)
and plain_text_reply — mocked Update/Context and patched repo functions, no
live DB or Telegram. Same approach as tests/test_ledger_async_handlers.py.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

from telegram.error import BadRequest

from stockping.alert_events import AlertEvent
from stockping.handlers import alerts
from stockping.workers import Worker


class FakePool:
    @asynccontextmanager
    async def connection(self):
        yield None


def make_query(data: str):
    return SimpleNamespace(data=data, answer=AsyncMock(), edit_message_reply_markup=AsyncMock())


def make_callback_update(query):
    return SimpleNamespace(callback_query=query)


def make_message(text: str = ""):
    return SimpleNamespace(text=text, reply_to_message=None, reply_text=AsyncMock())


def make_update(message):
    return SimpleNamespace(effective_message=message)


def make_context(worker: Worker | None = None):
    return SimpleNamespace(bot_data={"pool": FakePool()}, user_data={"worker": worker} if worker else {})


PIC = Worker(id=1, telegram_id=999, name="Sam", role="pic", is_active=True)
WORKER = Worker(id=2, telegram_id=111, name="Ali", role="worker", is_active=True)

ACKED_EVENT = AlertEvent(
    id=5,
    item_id=1,
    type="damage",
    idempotency_key="damage:1",
    message="⚠️ DAMAGED — x1",
    acknowledged_at="2026-01-01T00:00:00Z",
    escalation_count=1,
    last_notified_at=None,
    telegram_message_id=555,
    created_at=None,
)


# ── ack_callback ─────────────────────────────────────────────────────────


async def test_ack_button_acknowledges_the_alert_by_its_id_and_removes_the_button(monkeypatch):
    ack = AsyncMock(return_value=ACKED_EVENT)
    monkeypatch.setattr(alerts, "acknowledge_alert_event", ack)
    query = make_query("ack:5")

    await alerts.ack_callback(make_callback_update(query), make_context(PIC))

    ack.assert_awaited_once_with(None, 5)
    query.answer.assert_awaited_once_with(alerts.ACK_DONE_TEXT)
    query.edit_message_reply_markup.assert_awaited_once_with(reply_markup=None)


async def test_ack_button_from_a_non_pic_is_rejected_without_touching_the_db(monkeypatch):
    """Audit C2: acknowledgment used to run for any sender. Only the PIC may
    acknowledge — a worker who somehow taps/forges ack:<id> gets an alert."""
    ack = AsyncMock(side_effect=AssertionError("a worker must not acknowledge"))
    monkeypatch.setattr(alerts, "acknowledge_alert_event", ack)
    query = make_query("ack:5")

    await alerts.ack_callback(make_callback_update(query), make_context(WORKER))

    query.answer.assert_awaited_once_with(alerts.ACK_PIC_ONLY_TEXT, show_alert=True)
    query.edit_message_reply_markup.assert_not_awaited()


async def test_ack_button_from_an_unregistered_sender_is_rejected(monkeypatch):
    monkeypatch.setattr(alerts, "acknowledge_alert_event", AsyncMock(side_effect=AssertionError("no")))
    query = make_query("ack:5")

    await alerts.ack_callback(make_callback_update(query), make_context(None))

    assert query.answer.call_args.kwargs.get("show_alert") is True


async def test_ack_button_on_an_already_acknowledged_alert_says_so(monkeypatch):
    """Tapping the button on the original alert after already acknowledging
    from a reminder (or vice versa) — every copy points at the same row."""
    monkeypatch.setattr(alerts, "acknowledge_alert_event", AsyncMock(return_value=None))
    query = make_query("ack:5")

    await alerts.ack_callback(make_callback_update(query), make_context(PIC))

    query.answer.assert_awaited_once_with(alerts.ACK_ALREADY_TEXT)
    query.edit_message_reply_markup.assert_awaited_once_with(reply_markup=None)


async def test_ack_button_double_tap_does_not_raise_when_the_button_is_already_gone(monkeypatch):
    monkeypatch.setattr(alerts, "acknowledge_alert_event", AsyncMock(return_value=None))
    query = make_query("ack:5")
    query.edit_message_reply_markup = AsyncMock(side_effect=BadRequest("Message is not modified"))

    await alerts.ack_callback(make_callback_update(query), make_context(PIC))  # must not raise

    query.answer.assert_awaited_once_with(alerts.ACK_ALREADY_TEXT)


async def test_ack_button_db_error_answers_with_an_error_instead_of_raising(monkeypatch):
    monkeypatch.setattr(alerts, "acknowledge_alert_event", AsyncMock(side_effect=RuntimeError("connection reset")))
    query = make_query("ack:5")

    await alerts.ack_callback(make_callback_update(query), make_context(PIC))  # must not raise

    query.answer.assert_awaited_once_with(alerts.DB_ERROR_TEXT, show_alert=True)


# ── plain_text_reply ─────────────────────────────────────────────────────


async def test_plain_text_goes_to_the_guided_flow_first(monkeypatch):
    monkeypatch.setattr(alerts, "guided_text_reply", AsyncMock(return_value=True))
    confirmation = AsyncMock(side_effect=AssertionError("guided flow consumed it"))
    monkeypatch.setattr(alerts, "confirmation_reply", confirmation)
    update = make_update(make_message("6mm end mill"))

    await alerts.plain_text_reply(update, make_context(PIC))

    confirmation.assert_not_awaited()


async def test_plain_text_not_consumed_by_guided_falls_through_to_confirmation(monkeypatch):
    monkeypatch.setattr(alerts, "guided_text_reply", AsyncMock(return_value=False))
    confirmation = AsyncMock()
    monkeypatch.setattr(alerts, "confirmation_reply", confirmation)
    update = make_update(make_message("Y"))
    context = make_context(PIC)

    await alerts.plain_text_reply(update, context)

    confirmation.assert_awaited_once_with(update, context)


async def test_a_reply_to_an_alert_no_longer_acknowledges_anything(monkeypatch):
    """Reply-to acknowledgment was removed (audit C1/C2) — a reply is just
    plain text now, and must never reach alert_events."""
    monkeypatch.setattr(alerts, "acknowledge_alert_event", AsyncMock(side_effect=AssertionError("no reply-ack")))
    monkeypatch.setattr(alerts, "guided_text_reply", AsyncMock(return_value=False))
    monkeypatch.setattr(alerts, "confirmation_reply", AsyncMock())
    message = make_message("ok noted")
    message.reply_to_message = SimpleNamespace(message_id=555)

    await alerts.plain_text_reply(make_update(message), make_context(PIC))

    message.reply_text.assert_not_awaited()
