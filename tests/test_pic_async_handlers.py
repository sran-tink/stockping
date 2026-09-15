"""Handler-level tests for the PIC command set — mocked Update/Context and
patched repo functions, no live DB or Telegram. Same approach as
tests/test_ledger_async_handlers.py and tests/test_reports_async_handlers.py.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

from stockping.handlers import pic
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


def make_context(worker: Worker, args: list[str] | None = None):
    return SimpleNamespace(
        bot_data={"pool": FakePool(), "config": SimpleNamespace(site_tz=ZoneInfo("Asia/Kuala_Lumpur"))},
        user_data={"worker": worker},
        args=args or [],
    )


def reply_text_of(message) -> str:
    message.reply_text.assert_awaited_once()
    (text,), _ = message.reply_text.call_args
    return text


PIC = Worker(id=1, telegram_id=999, name="Sam", role="pic", is_active=True)
NON_PIC = Worker(id=2, telegram_id=111, name="Ali", role="worker", is_active=True)

ITEM = Item(
    id=7, code="cutting_oil", name="Cutting Oil", unit="litre",
    current_qty=Decimal("8"), reorder_threshold=Decimal("10"), is_active=True,
)


# ── PIC-only gate (checked once per command; low_command stands in) ──────


async def test_low_command_rejects_a_non_pic_sender(monkeypatch):
    blocked = AsyncMock(side_effect=AssertionError("must not query the DB for a non-PIC sender"))
    monkeypatch.setattr(pic, "get_low_stock_items", blocked)
    message = make_message()
    update = make_update(message)
    context = make_context(NON_PIC)

    await pic.low_command(update, context)

    assert reply_text_of(message) == pic.PIC_ONLY_TEXT
    blocked.assert_not_awaited()


# ── /low ───────────────────────────────────────────────────────────────


async def test_low_command_lists_low_stock_items(monkeypatch):
    monkeypatch.setattr(pic, "get_low_stock_items", AsyncMock(return_value=[ITEM]))
    message = make_message()
    update = make_update(message)
    context = make_context(PIC)

    await pic.low_command(update, context)

    assert "cutting_oil" in reply_text_of(message)


async def test_low_command_db_error_replies_generic_message(monkeypatch):
    monkeypatch.setattr(pic, "get_low_stock_items", AsyncMock(side_effect=RuntimeError("boom")))
    message = make_message()
    update = make_update(message)
    context = make_context(PIC)

    await pic.low_command(update, context)  # must not raise

    assert reply_text_of(message) == pic.DB_ERROR_TEXT


# ── /stock ─────────────────────────────────────────────────────────────


async def test_stock_command_rejects_a_non_pic_sender(monkeypatch):
    message = make_message()
    update = make_update(message)
    context = make_context(NON_PIC, args=["cutting_oil"])

    await pic.stock_command(update, context)

    assert reply_text_of(message) == pic.PIC_ONLY_TEXT


async def test_stock_command_missing_args_shows_usage(monkeypatch):
    message = make_message()
    update = make_update(message)
    context = make_context(PIC, args=[])

    await pic.stock_command(update, context)

    assert reply_text_of(message) == pic.USAGE_STOCK


async def test_stock_command_item_not_found(monkeypatch):
    monkeypatch.setattr(pic, "resolve_item", AsyncMock(return_value=ItemMatch(item=None, suggestion="cutting_oil")))
    message = make_message()
    update = make_update(message)
    context = make_context(PIC, args=["cutting_oyl"])

    await pic.stock_command(update, context)

    assert "Did you mean cutting_oil" in reply_text_of(message)


async def test_stock_command_reports_current_stock_and_history(monkeypatch):
    monkeypatch.setattr(pic, "resolve_item", AsyncMock(return_value=ItemMatch(item=ITEM)))
    monkeypatch.setattr(pic, "get_recent_transactions_for_item", AsyncMock(return_value=[]))
    message = make_message()
    update = make_update(message)
    context = make_context(PIC, args=["cutting_oil"])

    await pic.stock_command(update, context)

    assert "cutting_oil: 8 litre" in reply_text_of(message)


# ── /digest ────────────────────────────────────────────────────────────


async def test_digest_command_rejects_a_non_pic_sender(monkeypatch):
    message = make_message()
    update = make_update(message)
    context = make_context(NON_PIC)

    await pic.digest_command(update, context)

    assert reply_text_of(message) == pic.PIC_ONLY_TEXT


async def test_digest_command_builds_the_daily_summary(monkeypatch):
    monkeypatch.setattr(pic, "get_totals_since", AsyncMock(return_value=[]))
    monkeypatch.setattr(pic, "get_low_stock_items", AsyncMock(return_value=[]))
    monkeypatch.setattr(pic, "get_unacknowledged_after_max_escalations", AsyncMock(return_value=[]))
    message = make_message()
    update = make_update(message)
    context = make_context(PIC)

    await pic.digest_command(update, context)

    assert reply_text_of(message).startswith("📊 Digest for ")


# ── /additem ───────────────────────────────────────────────────────────


async def test_additem_command_rejects_a_non_pic_sender(monkeypatch):
    message = make_message()
    update = make_update(message)
    context = make_context(NON_PIC, args=["cutting_oil", "litre", "10", "Cutting", "Oil"])

    await pic.additem_command(update, context)

    assert reply_text_of(message) == pic.PIC_ONLY_TEXT


async def test_additem_command_missing_args_shows_usage(monkeypatch):
    message = make_message()
    update = make_update(message)
    context = make_context(PIC, args=["cutting_oil", "litre", "10"])

    await pic.additem_command(update, context)

    assert reply_text_of(message) == pic.USAGE_ADDITEM


async def test_additem_command_rejects_code_with_spaces(monkeypatch):
    message = make_message()
    update = make_update(message)
    context = make_context(PIC, args=["cutting oil", "litre", "10", "Cutting", "Oil"])

    await pic.additem_command(update, context)

    assert reply_text_of(message) == pic.ITEM_CODE_HAS_SPACES_TEXT


async def test_additem_command_rejects_a_negative_threshold(monkeypatch):
    message = make_message()
    update = make_update(message)
    context = make_context(PIC, args=["cutting_oil", "litre", "-1", "Cutting", "Oil"])

    await pic.additem_command(update, context)

    assert reply_text_of(message) == pic.THRESHOLD_NOT_VALID_TEXT


async def test_additem_command_rejects_a_duplicate_code(monkeypatch):
    monkeypatch.setattr(pic, "item_code_exists", AsyncMock(return_value=True))
    insert = AsyncMock(side_effect=AssertionError("must not insert a duplicate code"))
    monkeypatch.setattr(pic, "insert_item", insert)
    message = make_message()
    update = make_update(message)
    context = make_context(PIC, args=["cutting_oil", "litre", "10", "Cutting", "Oil"])

    await pic.additem_command(update, context)

    assert "already exists" in reply_text_of(message)
    insert.assert_not_awaited()


async def test_additem_command_creates_the_item(monkeypatch):
    monkeypatch.setattr(pic, "item_code_exists", AsyncMock(return_value=False))
    monkeypatch.setattr(pic, "insert_item", AsyncMock(return_value=ITEM))
    message = make_message()
    update = make_update(message)
    context = make_context(PIC, args=["cutting_oil", "litre", "10", "Cutting", "Oil"])

    await pic.additem_command(update, context)

    assert "✅ Added cutting_oil" in reply_text_of(message)


# ── /setthreshold ──────────────────────────────────────────────────────


async def test_setthreshold_command_rejects_a_non_pic_sender(monkeypatch):
    message = make_message()
    update = make_update(message)
    context = make_context(NON_PIC, args=["cutting_oil", "5"])

    await pic.setthreshold_command(update, context)

    assert reply_text_of(message) == pic.PIC_ONLY_TEXT


async def test_setthreshold_command_rejects_a_non_numeric_qty(monkeypatch):
    message = make_message()
    update = make_update(message)
    context = make_context(PIC, args=["cutting_oil", "abc"])

    await pic.setthreshold_command(update, context)

    assert reply_text_of(message) == pic.THRESHOLD_NOT_VALID_TEXT


async def test_setthreshold_command_item_not_found(monkeypatch):
    monkeypatch.setattr(pic, "resolve_item", AsyncMock(return_value=ItemMatch(item=None, suggestion=None)))
    message = make_message()
    update = make_update(message)
    context = make_context(PIC, args=["nonexistent", "5"])

    await pic.setthreshold_command(update, context)

    assert "No item" in reply_text_of(message)


async def test_setthreshold_command_updates_the_threshold(monkeypatch):
    monkeypatch.setattr(pic, "resolve_item", AsyncMock(return_value=ItemMatch(item=ITEM)))
    updated = Item(**{**ITEM.__dict__, "reorder_threshold": Decimal("5")})
    update_fn = AsyncMock(return_value=updated)
    monkeypatch.setattr(pic, "update_item_threshold", update_fn)
    message = make_message()
    update = make_update(message)
    context = make_context(PIC, args=["cutting_oil", "5"])

    await pic.setthreshold_command(update, context)

    update_fn.assert_awaited_once_with(None, ITEM.id, Decimal("5"))
    assert "threshold set to 5" in reply_text_of(message)


# ── /adduser ───────────────────────────────────────────────────────────


async def test_adduser_command_rejects_a_non_pic_sender(monkeypatch):
    message = make_message()
    update = make_update(message)
    context = make_context(NON_PIC, args=["123456789", "Ali", "worker"])

    await pic.adduser_command(update, context)

    assert reply_text_of(message) == pic.PIC_ONLY_TEXT


async def test_adduser_command_missing_args_shows_usage(monkeypatch):
    message = make_message()
    update = make_update(message)
    context = make_context(PIC, args=["123456789", "worker"])

    await pic.adduser_command(update, context)

    assert reply_text_of(message) == pic.USAGE_ADDUSER


async def test_adduser_command_rejects_an_invalid_role(monkeypatch):
    message = make_message()
    update = make_update(message)
    context = make_context(PIC, args=["123456789", "Ali", "admin"])

    await pic.adduser_command(update, context)

    assert reply_text_of(message) == pic.USAGE_ADDUSER


async def test_adduser_command_rejects_a_non_numeric_telegram_id(monkeypatch):
    message = make_message()
    update = make_update(message)
    context = make_context(PIC, args=["notanumber", "Ali", "worker"])

    await pic.adduser_command(update, context)

    assert reply_text_of(message) == pic.USAGE_ADDUSER


async def test_adduser_command_rejects_a_second_active_pic(monkeypatch):
    existing_pic = Worker(id=5, telegram_id=555, name="Existing", role="pic", is_active=True)
    monkeypatch.setattr(pic, "get_active_pic", AsyncMock(return_value=existing_pic))
    insert = AsyncMock(side_effect=AssertionError("must not insert a second active pic"))
    monkeypatch.setattr(pic, "insert_worker", insert)
    message = make_message()
    update = make_update(message)
    context = make_context(PIC, args=["123456789", "New", "Pic", "pic"])

    await pic.adduser_command(update, context)

    assert "Existing" in reply_text_of(message)
    insert.assert_not_awaited()


async def test_adduser_command_rejects_an_already_registered_telegram_id(monkeypatch):
    monkeypatch.setattr(pic, "telegram_id_exists", AsyncMock(return_value=True))
    insert = AsyncMock(side_effect=AssertionError("must not insert a duplicate telegram_id"))
    monkeypatch.setattr(pic, "insert_worker", insert)
    message = make_message()
    update = make_update(message)
    context = make_context(PIC, args=["123456789", "Ali", "worker"])

    await pic.adduser_command(update, context)

    assert "already registered" in reply_text_of(message)
    insert.assert_not_awaited()


async def test_adduser_command_creates_the_worker(monkeypatch):
    monkeypatch.setattr(pic, "telegram_id_exists", AsyncMock(return_value=False))
    new_worker = Worker(id=9, telegram_id=123456789, name="Ali Bin Ahmad", role="worker", is_active=True)
    monkeypatch.setattr(pic, "insert_worker", AsyncMock(return_value=new_worker))
    message = make_message()
    update = make_update(message)
    context = make_context(PIC, args=["123456789", "Ali", "Bin", "Ahmad", "worker"])

    await pic.adduser_command(update, context)

    assert reply_text_of(message) == "✅ Added Ali Bin Ahmad as worker (ID 123456789)."


# ── /count ─────────────────────────────────────────────────────────────


async def test_count_command_rejects_a_non_pic_sender(monkeypatch):
    message = make_message()
    update = make_update(message)
    context = make_context(NON_PIC, args=["cutting_oil", "11"])

    await pic.count_command(update, context)

    assert reply_text_of(message) == pic.PIC_ONLY_TEXT


async def test_count_command_missing_args_shows_usage(monkeypatch):
    message = make_message()
    update = make_update(message)
    context = make_context(PIC, args=["cutting_oil"])

    await pic.count_command(update, context)

    assert reply_text_of(message) == pic.USAGE_COUNT


async def test_count_command_rejects_a_negative_qty(monkeypatch):
    message = make_message()
    update = make_update(message)
    context = make_context(PIC, args=["cutting_oil", "-1"])

    await pic.count_command(update, context)

    assert reply_text_of(message) == pic.COUNT_QTY_NOT_VALID_TEXT


async def test_count_command_item_not_found(monkeypatch):
    monkeypatch.setattr(pic, "resolve_item", AsyncMock(return_value=ItemMatch(item=None, suggestion=None)))
    message = make_message()
    update = make_update(message)
    context = make_context(PIC, args=["nonexistent", "11"])

    await pic.count_command(update, context)

    assert "No item" in reply_text_of(message)


async def test_count_command_records_an_increase_as_adjustment_up(monkeypatch):
    monkeypatch.setattr(pic, "resolve_item", AsyncMock(return_value=ItemMatch(item=ITEM)))
    updated = Item(**{**ITEM.__dict__, "current_qty": Decimal("11")})
    insert = AsyncMock(return_value=TransactionResult(transaction_id=1, item=updated))
    monkeypatch.setattr(pic, "insert_transaction", insert)
    message = make_message()
    update = make_update(message)
    context = make_context(PIC, args=["cutting_oil", "11"])

    await pic.count_command(update, context)

    insert.assert_awaited_once_with(
        None, item_id=ITEM.id, worker_id=PIC.id, type="adjustment_up", qty=Decimal("3"), note="physical count"
    )
    assert reply_text_of(message) == "✅ Count recorded: cutting_oil was 8, now 11 litre (+3)."


async def test_count_command_records_a_decrease_as_adjustment_down(monkeypatch):
    monkeypatch.setattr(pic, "resolve_item", AsyncMock(return_value=ItemMatch(item=ITEM)))
    updated = Item(**{**ITEM.__dict__, "current_qty": Decimal("5")})
    insert = AsyncMock(return_value=TransactionResult(transaction_id=1, item=updated))
    monkeypatch.setattr(pic, "insert_transaction", insert)
    message = make_message()
    update = make_update(message)
    context = make_context(PIC, args=["cutting_oil", "5"])

    await pic.count_command(update, context)

    insert.assert_awaited_once_with(
        None, item_id=ITEM.id, worker_id=PIC.id, type="adjustment_down", qty=Decimal("3"), note="physical count"
    )
    assert reply_text_of(message) == "✅ Count recorded: cutting_oil was 8, now 5 litre (-3)."


async def test_count_command_no_change_skips_the_ledger(monkeypatch):
    monkeypatch.setattr(pic, "resolve_item", AsyncMock(return_value=ItemMatch(item=ITEM)))
    insert = AsyncMock(side_effect=AssertionError("must not ledger a no-op count"))
    monkeypatch.setattr(pic, "insert_transaction", insert)
    message = make_message()
    update = make_update(message)
    context = make_context(PIC, args=["cutting_oil", "8"])

    await pic.count_command(update, context)

    insert.assert_not_awaited()
    assert reply_text_of(message) == "✅ cutting_oil already matches: 8 litre. No change made."


async def test_count_command_db_error_replies_generic_message(monkeypatch):
    monkeypatch.setattr(pic, "resolve_item", AsyncMock(side_effect=RuntimeError("boom")))
    message = make_message()
    update = make_update(message)
    context = make_context(PIC, args=["cutting_oil", "11"])

    await pic.count_command(update, context)  # must not raise

    assert reply_text_of(message) == pic.DB_ERROR_TEXT
