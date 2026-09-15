"""Handler-level tests for use_command, restock_command, and
confirmation_reply — mocked Update/Context and patched repo functions, no
live DB or Telegram. Same approach as tests/test_registration_gate.py.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

from stockping.handlers import ledger
from stockping.items import Item, ItemMatch
from stockping.pending_confirmations import PendingConfirmation
from stockping.transactions import TransactionResult
from stockping.workers import Worker


class FakePool:
    """Enough of AsyncConnectionPool's interface for the handlers to run.

    Every function that would touch the DB is patched per-test, so the
    yielded "connection" is never actually used.
    """

    @asynccontextmanager
    async def connection(self):
        yield None


def make_message(text: str = ""):
    return SimpleNamespace(text=text, reply_text=AsyncMock())


def make_update(message):
    return SimpleNamespace(effective_message=message)


def make_context(worker: Worker | None, args: list[str] | None = None):
    return SimpleNamespace(
        bot_data={"pool": FakePool()},
        user_data={"worker": worker} if worker is not None else {},
        args=args or [],
    )


WORKER = Worker(id=1, telegram_id=111, name="Ali", role="worker", is_active=True)

ITEM = Item(
    id=7,
    code="cutting_oil",
    name="Cutting Oil",
    unit="litre",
    current_qty=Decimal("8"),
    reorder_threshold=Decimal("10"),
    is_active=True,
)


def reply_text_of(message) -> str:
    message.reply_text.assert_awaited_once()
    (text,), _ = message.reply_text.call_args
    return text


# ── use_command ──────────────────────────────────────────────────────────


async def test_use_missing_args_shows_usage(monkeypatch):
    monkeypatch.setattr(ledger, "resolve_item", AsyncMock(side_effect=AssertionError("must not hit the DB")))
    message = make_message()
    update = make_update(message)
    context = make_context(WORKER, args=["cutting_oil"])

    await ledger.use_command(update, context)

    assert reply_text_of(message) == ledger.USAGE_USE


async def test_use_non_numeric_qty(monkeypatch):
    monkeypatch.setattr(ledger, "resolve_item", AsyncMock(side_effect=AssertionError("must not hit the DB")))
    message = make_message()
    update = make_update(message)
    context = make_context(WORKER, args=["cutting_oil", "two"])

    await ledger.use_command(update, context)

    assert reply_text_of(message) == ledger.build_qty_not_numeric_reply("use")


async def test_use_zero_qty_rejected(monkeypatch):
    monkeypatch.setattr(ledger, "resolve_item", AsyncMock(side_effect=AssertionError("must not hit the DB")))
    message = make_message()
    update = make_update(message)
    context = make_context(WORKER, args=["cutting_oil", "0"])

    await ledger.use_command(update, context)

    assert reply_text_of(message) == ledger.QTY_NOT_POSITIVE_TEXT


async def test_use_item_not_found_with_suggestion(monkeypatch):
    monkeypatch.setattr(ledger, "resolve_item", AsyncMock(return_value=ItemMatch(item=None, suggestion="cutting_oil")))
    insert = AsyncMock(side_effect=AssertionError("must not ledger a not-found item"))
    monkeypatch.setattr(ledger, "insert_transaction", insert)
    message = make_message()
    update = make_update(message)
    context = make_context(WORKER, args=["cutting_oyl", "2"])

    await ledger.use_command(update, context)

    reply = reply_text_of(message)
    assert "Did you mean cutting_oil" in reply
    insert.assert_not_awaited()


async def test_use_within_stock_records_transaction(monkeypatch):
    monkeypatch.setattr(ledger, "resolve_item", AsyncMock(return_value=ItemMatch(item=ITEM)))
    updated = Item(**{**ITEM.__dict__, "current_qty": Decimal("6")})
    insert = AsyncMock(return_value=TransactionResult(transaction_id=101, item=updated))
    monkeypatch.setattr(ledger, "insert_transaction", insert)
    upsert_pending = AsyncMock(side_effect=AssertionError("must not create a pending confirmation"))
    monkeypatch.setattr(ledger, "upsert_pending_confirmation", upsert_pending)
    message = make_message()
    update = make_update(message)
    context = make_context(WORKER, args=["cutting_oil", "2", "line", "A"])

    await ledger.use_command(update, context)

    insert.assert_awaited_once_with(None, item_id=ITEM.id, worker_id=WORKER.id, type="use", qty=Decimal("2"), note="line A")
    reply = reply_text_of(message)
    assert "2 litre cutting_oil used" in reply
    assert "Remaining: 6 litre" in reply


async def test_use_exceeding_stock_creates_pending_confirmation_instead_of_ledgering(monkeypatch):
    monkeypatch.setattr(ledger, "resolve_item", AsyncMock(return_value=ItemMatch(item=ITEM)))
    insert = AsyncMock(side_effect=AssertionError("must not ledger before confirmation"))
    monkeypatch.setattr(ledger, "insert_transaction", insert)
    upsert_pending = AsyncMock()
    monkeypatch.setattr(ledger, "upsert_pending_confirmation", upsert_pending)
    message = make_message()
    update = make_update(message)
    context = make_context(WORKER, args=["cutting_oil", "10"])

    await ledger.use_command(update, context)

    upsert_pending.assert_awaited_once_with(None, telegram_id=WORKER.telegram_id, item_id=ITEM.id, qty=Decimal("10"), note=None)
    insert.assert_not_awaited()
    reply = reply_text_of(message)
    assert "Only 8 left" in reply
    assert "Reply Y to confirm" in reply


async def test_use_db_error_replies_generic_message_and_does_not_raise(monkeypatch):
    monkeypatch.setattr(ledger, "resolve_item", AsyncMock(side_effect=RuntimeError("connection reset")))
    message = make_message()
    update = make_update(message)
    context = make_context(WORKER, args=["cutting_oil", "2"])

    await ledger.use_command(update, context)  # must not raise

    assert reply_text_of(message) == ledger.DB_ERROR_TEXT


# ── restock_command ──────────────────────────────────────────────────────


async def test_restock_missing_args_shows_usage(monkeypatch):
    monkeypatch.setattr(ledger, "resolve_item", AsyncMock(side_effect=AssertionError("must not hit the DB")))
    message = make_message()
    update = make_update(message)
    context = make_context(WORKER, args=["cutting_oil"])

    await ledger.restock_command(update, context)

    assert reply_text_of(message) == ledger.USAGE_RESTOCK


async def test_restock_records_transaction_and_never_checks_pending_confirmations(monkeypatch):
    monkeypatch.setattr(ledger, "resolve_item", AsyncMock(return_value=ItemMatch(item=ITEM)))
    updated = Item(**{**ITEM.__dict__, "current_qty": Decimal("18")})
    insert = AsyncMock(return_value=TransactionResult(transaction_id=102, item=updated))
    monkeypatch.setattr(ledger, "insert_transaction", insert)
    message = make_message()
    update = make_update(message)
    context = make_context(WORKER, args=["cutting_oil", "10"])

    await ledger.restock_command(update, context)

    insert.assert_awaited_once_with(None, item_id=ITEM.id, worker_id=WORKER.id, type="restock", qty=Decimal("10"), note=None)
    reply = reply_text_of(message)
    assert "10 litre cutting_oil restocked" in reply
    assert "Now: 18 litre" in reply


# ── confirmation_reply ───────────────────────────────────────────────────


async def test_confirmation_ignores_non_yn_text(monkeypatch):
    get_pending = AsyncMock(side_effect=AssertionError("must not query pending confirmations"))
    monkeypatch.setattr(ledger, "get_pending_confirmation", get_pending)
    message = make_message("hello")
    update = make_update(message)
    context = make_context(WORKER)

    await ledger.confirmation_reply(update, context)

    message.reply_text.assert_not_called()


async def test_confirmation_ignores_unregistered_sender(monkeypatch):
    get_pending = AsyncMock(side_effect=AssertionError("must not query pending confirmations"))
    monkeypatch.setattr(ledger, "get_pending_confirmation", get_pending)
    message = make_message("Y")
    update = make_update(message)
    context = make_context(None)

    await ledger.confirmation_reply(update, context)

    message.reply_text.assert_not_called()


async def test_confirmation_yes_with_no_pending_row_is_ignored(monkeypatch):
    monkeypatch.setattr(ledger, "get_pending_confirmation", AsyncMock(return_value=None))
    delete = AsyncMock(side_effect=AssertionError("nothing to delete"))
    monkeypatch.setattr(ledger, "delete_pending_confirmation", delete)
    message = make_message("Y")
    update = make_update(message)
    context = make_context(WORKER)

    await ledger.confirmation_reply(update, context)

    message.reply_text.assert_not_called()


async def test_confirmation_yes_ledgers_the_use_and_clears_the_pending_row(monkeypatch):
    pending = PendingConfirmation(telegram_id=WORKER.telegram_id, item_id=ITEM.id, qty=Decimal("10"), note="line A", created_at=None)
    monkeypatch.setattr(ledger, "get_pending_confirmation", AsyncMock(return_value=pending))
    delete = AsyncMock()
    monkeypatch.setattr(ledger, "delete_pending_confirmation", delete)
    updated = Item(**{**ITEM.__dict__, "current_qty": Decimal("-2")})
    insert = AsyncMock(return_value=TransactionResult(transaction_id=103, item=updated))
    monkeypatch.setattr(ledger, "insert_transaction", insert)
    message = make_message("y")
    update = make_update(message)
    context = make_context(WORKER)

    await ledger.confirmation_reply(update, context)

    delete.assert_awaited_once_with(None, WORKER.telegram_id)
    insert.assert_awaited_once_with(None, item_id=ITEM.id, worker_id=WORKER.id, type="use", qty=Decimal("10"), note="line A")
    reply = reply_text_of(message)
    assert "10 litre cutting_oil used" in reply
    assert "Remaining: -2 litre" in reply


async def test_confirmation_no_discards_without_ledgering(monkeypatch):
    pending = PendingConfirmation(telegram_id=WORKER.telegram_id, item_id=ITEM.id, qty=Decimal("10"), note=None, created_at=None)
    monkeypatch.setattr(ledger, "get_pending_confirmation", AsyncMock(return_value=pending))
    delete = AsyncMock()
    monkeypatch.setattr(ledger, "delete_pending_confirmation", delete)
    insert = AsyncMock(side_effect=AssertionError("must not ledger on decline"))
    monkeypatch.setattr(ledger, "insert_transaction", insert)
    message = make_message("N")
    update = make_update(message)
    context = make_context(WORKER)

    await ledger.confirmation_reply(update, context)

    delete.assert_awaited_once_with(None, WORKER.telegram_id)
    insert.assert_not_awaited()
    assert reply_text_of(message) == ledger.USE_CANCELLED_TEXT
