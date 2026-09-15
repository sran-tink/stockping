"""Handler-level tests for list_command — mocked Update/Context and patched
repo functions, no live DB or Telegram. Same approach as
tests/test_ledger_async_handlers.py.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

from stockping.handlers import catalog
from stockping.items import Item
from stockping.workers import Worker


class FakePool:
    @asynccontextmanager
    async def connection(self):
        yield None


def make_message():
    return SimpleNamespace(reply_text=AsyncMock())


def make_update(message):
    return SimpleNamespace(effective_message=message)


def make_context(worker: Worker, args: list[str] | None = None):
    return SimpleNamespace(bot_data={"pool": FakePool()}, user_data={"worker": worker}, args=args or [])


def reply_text_of(message) -> str:
    message.reply_text.assert_awaited_once()
    (text,), _ = message.reply_text.call_args
    return text


WORKER = Worker(id=1, telegram_id=111, name="Ali", role="worker", is_active=True)

ITEM = Item(
    id=7, code="cutting_oil", name="Cutting Oil", unit="litre",
    current_qty=Decimal("8"), reorder_threshold=Decimal("10"), is_active=True,
)


async def test_list_command_with_no_args_lists_everything(monkeypatch):
    list_fn = AsyncMock(return_value=[ITEM])
    monkeypatch.setattr(catalog, "list_items", list_fn)
    message = make_message()
    update = make_update(message)
    context = make_context(WORKER, args=[])

    await catalog.list_command(update, context)

    list_fn.assert_awaited_once_with(None, None)
    assert "cutting_oil" in reply_text_of(message)


async def test_list_command_joins_args_as_the_search_term(monkeypatch):
    list_fn = AsyncMock(return_value=[])
    monkeypatch.setattr(catalog, "list_items", list_fn)
    message = make_message()
    update = make_update(message)
    context = make_context(WORKER, args=["cutting", "oil"])

    await catalog.list_command(update, context)

    list_fn.assert_awaited_once_with(None, "cutting oil")
    assert reply_text_of(message) == "❓ No items match 'cutting oil'."


async def test_list_command_db_error_replies_generic_message(monkeypatch):
    monkeypatch.setattr(catalog, "list_items", AsyncMock(side_effect=RuntimeError("boom")))
    message = make_message()
    update = make_update(message)
    context = make_context(WORKER, args=[])

    await catalog.list_command(update, context)  # must not raise

    assert reply_text_of(message) == catalog.DB_ERROR_TEXT
