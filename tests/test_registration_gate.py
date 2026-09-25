"""Handler-level tests for registration_gate, start, and help_command.

These mock python-telegram-bot's Update/Context and patch
get_worker_by_telegram_id — no live Telegram connection and no live
Postgres required. They exist specifically to close the gap flagged in
docs/progress_mile1.md: build_start_reply/build_help_text were tested as pure
functions, but the actual async handlers that read context.bot_data,
context.user_data, and call update.effective_message.reply_text() had no
coverage of their own.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram.constants import MessageEntityType
from telegram.ext import ApplicationHandlerStop

from stockping.handlers import basic
from stockping.workers import Worker


class FakePool:
    """Enough of AsyncConnectionPool's interface for registration_gate to run.

    get_worker_by_telegram_id is patched in every test below, so the
    yielded "connection" is never actually used — it only needs to satisfy
    `async with pool.connection() as conn:`.
    """

    @asynccontextmanager
    async def connection(self):
        yield None


def make_update(telegram_id: int, text: str):
    """A minimal mocked Update: effective_user.id, effective_message.text,
    and a BOT_COMMAND entity at offset 0 when text looks like a command —
    matching what _command_name() reads.
    """
    entities = ()
    if text.startswith("/"):
        command_len = len(text.split()[0])
        entities = (SimpleNamespace(type=MessageEntityType.BOT_COMMAND, offset=0, length=command_len),)

    message = SimpleNamespace(text=text, entities=entities, reply_text=AsyncMock())
    user = SimpleNamespace(id=telegram_id)
    update = SimpleNamespace(effective_user=user, effective_message=message, callback_query=None)
    return update, message


def make_context(worker: Worker | None = None):
    return SimpleNamespace(bot_data={"pool": FakePool()}, user_data={"worker": worker} if worker is not None else {})


def make_callback_update(telegram_id: int):
    """A minimal mocked Update carrying a callback_query — effective_message
    resolves to the *original bot message* being tapped, never a command,
    which is exactly the gap registration_gate's callback branch closes."""
    query = SimpleNamespace(
        message=SimpleNamespace(text="Use 2 litre cutting_oil, leaving 6?", entities=(), message_id=555),
        answer=AsyncMock(),
    )
    user = SimpleNamespace(id=telegram_id)
    update = SimpleNamespace(effective_user=user, effective_message=query.message, callback_query=query)
    return update, query


SOME_WORKER = Worker(id=1, telegram_id=111, name="Ali", role="worker", is_active=True)
SOME_PIC = Worker(id=2, telegram_id=222, name="Sam", role="pic", is_active=True)


# ── registration_gate ──────────────────────────────────────────────────


async def test_gate_lets_unregistered_sender_reach_start(monkeypatch):
    monkeypatch.setattr(basic, "get_worker_by_telegram_id", AsyncMock(return_value=None))
    update, message = make_update(999, "/start")
    context = make_context()

    await basic.registration_gate(update, context)  # must not raise

    assert context.user_data["worker"] is None
    message.reply_text.assert_not_called()


async def test_gate_lets_unregistered_sender_reach_help(monkeypatch):
    monkeypatch.setattr(basic, "get_worker_by_telegram_id", AsyncMock(return_value=None))
    update, message = make_update(999, "/help")
    context = make_context()

    await basic.registration_gate(update, context)

    assert context.user_data["worker"] is None
    message.reply_text.assert_not_called()


async def test_gate_blocks_unregistered_sender_on_other_commands(monkeypatch):
    monkeypatch.setattr(basic, "get_worker_by_telegram_id", AsyncMock(return_value=None))
    update, message = make_update(999, "/use cutting_oil 2")
    context = make_context()

    with pytest.raises(ApplicationHandlerStop):
        await basic.registration_gate(update, context)

    message.reply_text.assert_awaited_once()
    (reply_text,), _ = message.reply_text.call_args
    assert "not registered" in reply_text.lower()
    assert "999" in reply_text


async def test_gate_passes_through_registered_worker(monkeypatch):
    monkeypatch.setattr(basic, "get_worker_by_telegram_id", AsyncMock(return_value=SOME_WORKER))
    update, message = make_update(111, "/use cutting_oil 2")
    context = make_context()

    await basic.registration_gate(update, context)  # must not raise

    assert context.user_data["worker"] == SOME_WORKER
    message.reply_text.assert_not_called()


async def test_gate_ignores_plain_text_with_no_command(monkeypatch):
    lookup = AsyncMock(return_value=None)
    monkeypatch.setattr(basic, "get_worker_by_telegram_id", lookup)
    update, message = make_update(999, "just chatting")
    context = make_context()

    await basic.registration_gate(update, context)  # must not raise

    lookup.assert_awaited_once()  # still looks the sender up once
    message.reply_text.assert_not_called()  # but never replies for plain text


async def test_gate_rejects_an_unregistered_senders_callback(monkeypatch):
    monkeypatch.setattr(basic, "get_worker_by_telegram_id", AsyncMock(return_value=None))
    update, query = make_callback_update(999)
    context = make_context()

    with pytest.raises(ApplicationHandlerStop):
        await basic.registration_gate(update, context)

    query.answer.assert_awaited_once()
    (text,), kwargs = query.answer.call_args
    assert "not registered" in text.lower()
    assert kwargs.get("show_alert") is True


async def test_gate_lets_a_registered_senders_callback_through(monkeypatch):
    monkeypatch.setattr(basic, "get_worker_by_telegram_id", AsyncMock(return_value=SOME_WORKER))
    update, query = make_callback_update(111)
    context = make_context()

    await basic.registration_gate(update, context)  # must not raise

    assert context.user_data["worker"] == SOME_WORKER
    query.answer.assert_not_called()


async def test_gate_noop_when_no_effective_user(monkeypatch):
    async def fail_if_called(conn, telegram_id):
        raise AssertionError("should not query the DB when there's no user")

    monkeypatch.setattr(basic, "get_worker_by_telegram_id", fail_if_called)
    update = SimpleNamespace(effective_user=None, effective_message=None)
    context = make_context()

    await basic.registration_gate(update, context)  # must return early, not raise


# ── start / help_command ────────────────────────────────────────────────


async def test_start_handler_greets_registered_worker():
    update, message = make_update(111, "/start")
    context = make_context(worker=SOME_WORKER)

    await basic.start(update, context)

    message.reply_text.assert_awaited_once()
    (reply_text,), _ = message.reply_text.call_args
    assert "Ali" in reply_text


async def test_start_handler_tells_unregistered_sender_their_id():
    update, message = make_update(999, "/start")
    context = make_context(worker=None)

    await basic.start(update, context)

    message.reply_text.assert_awaited_once()
    (reply_text,), _ = message.reply_text.call_args
    assert "999" in reply_text
    assert "not registered" in reply_text.lower()


async def test_help_handler_uses_pic_text_for_pic_role():
    update, message = make_update(222, "/help")
    context = make_context(worker=SOME_PIC)

    await basic.help_command(update, context)

    message.reply_text.assert_awaited_once()
    (reply_text,), _ = message.reply_text.call_args
    assert reply_text == basic.build_help_text("pic")


async def test_help_handler_defaults_to_worker_text_when_unregistered():
    update, message = make_update(999, "/help")
    context = make_context(worker=None)

    await basic.help_command(update, context)

    message.reply_text.assert_awaited_once()
    (reply_text,), _ = message.reply_text.call_args
    assert reply_text == basic.build_help_text("worker")
