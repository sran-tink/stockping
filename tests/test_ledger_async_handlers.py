"""Handler-level tests for use_command and restock_command — mocked
Update/Context and patched repo functions, no live DB or Telegram. Same
approach as tests/test_registration_gate.py.

Since milestone 7, neither handler writes to the ledger directly: they
stage a pending_actions row and send a Yes/No prompt. The actual write
(apply_use/apply_restock) is tested in tests/test_confirm.py, alongside
the callback/plain-text-fallback dispatch that calls them.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

from stockping.handlers import ledger
from stockping.items import Item, ItemMatch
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
    return SimpleNamespace(text=text, reply_text=AsyncMock(return_value=SimpleNamespace(message_id=555)))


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


def patch_staging(monkeypatch):
    """Patch the DB calls handlers/keyboards.py's stage_and_send_confirm /
    stage_item_picker make (upsert_pending_action, set_pending_action_message_id),
    and return them so a test can assert on calls. ledger.py/reports.py/pic.py
    call the staging *helpers*, not these directly, so they must be patched
    on the keyboards module, where the helpers actually look them up."""
    from stockping.handlers import keyboards

    upsert = AsyncMock()
    set_msg_id = AsyncMock()
    monkeypatch.setattr(keyboards, "upsert_pending_action", upsert)
    monkeypatch.setattr(keyboards, "set_pending_action_message_id", set_msg_id)
    return upsert, set_msg_id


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


async def test_use_item_not_found_with_single_suggestion(monkeypatch):
    monkeypatch.setattr(ledger, "resolve_item", AsyncMock(return_value=ItemMatch(item=None, suggestion="cutting_oil")))
    message = make_message()
    update = make_update(message)
    context = make_context(WORKER, args=["cutting_oyl", "2"])

    await ledger.use_command(update, context)

    reply = reply_text_of(message)
    assert "Did you mean cutting_oil" in reply


async def test_use_item_ambiguous_stages_a_picker_instead_of_replying(monkeypatch):
    monkeypatch.setattr(
        ledger, "resolve_item", AsyncMock(return_value=ItemMatch(item=None, candidates=("cutting_oil", "cutting_wax")))
    )
    upsert, set_msg_id = patch_staging(monkeypatch)
    message = make_message()
    update = make_update(message)
    context = make_context(WORKER, args=["cutting_", "2"])

    await ledger.use_command(update, context)

    upsert.assert_awaited_once()
    kwargs = upsert.call_args.kwargs
    assert kwargs["action_type"] == "pick_item"
    assert kwargs["payload"]["resume_action_type"] == "use"
    assert kwargs["payload"]["candidates"] == ["cutting_oil", "cutting_wax"]
    reply = reply_text_of(message)
    assert "cutting_oil" in reply and "cutting_wax" in reply


async def test_use_within_stock_stages_a_confirmation_instead_of_ledgering(monkeypatch):
    monkeypatch.setattr(ledger, "resolve_item", AsyncMock(return_value=ItemMatch(item=ITEM)))
    upsert, set_msg_id = patch_staging(monkeypatch)
    message = make_message()
    update = make_update(message)
    context = make_context(WORKER, args=["cutting_oil", "2", "line", "A"])

    await ledger.use_command(update, context)

    upsert.assert_awaited_once_with(
        None, telegram_id=WORKER.telegram_id, action_type="use",
        payload={"item_id": ITEM.id, "item_code": ITEM.code, "qty": "2", "note": "line A"},
        prompt=ledger.build_use_stage_prompt(ITEM, Decimal("2"), Decimal("6")),
    )
    set_msg_id.assert_awaited_once_with(None, WORKER.telegram_id, 555)
    reply = reply_text_of(message)
    assert "Use 2 litre cutting_oil" in reply
    assert "leaving 6 litre" in reply


async def test_use_exceeding_stock_stages_the_overshoot_prompt(monkeypatch):
    monkeypatch.setattr(ledger, "resolve_item", AsyncMock(return_value=ItemMatch(item=ITEM)))
    upsert, set_msg_id = patch_staging(monkeypatch)
    message = make_message()
    update = make_update(message)
    context = make_context(WORKER, args=["cutting_oil", "10"])

    await ledger.use_command(update, context)

    upsert.assert_awaited_once_with(
        None, telegram_id=WORKER.telegram_id, action_type="use",
        payload={"item_id": ITEM.id, "item_code": ITEM.code, "qty": "10", "note": None},
        prompt=ledger.build_use_stage_prompt(ITEM, Decimal("10"), Decimal("-2")),
    )
    reply = reply_text_of(message)
    assert "Only 8 left" in reply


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


async def test_restock_stages_a_confirmation_instead_of_ledgering(monkeypatch):
    monkeypatch.setattr(ledger, "resolve_item", AsyncMock(return_value=ItemMatch(item=ITEM)))
    upsert, set_msg_id = patch_staging(monkeypatch)
    message = make_message()
    update = make_update(message)
    context = make_context(WORKER, args=["cutting_oil", "10"])

    await ledger.restock_command(update, context)

    upsert.assert_awaited_once_with(
        None, telegram_id=WORKER.telegram_id, action_type="restock",
        payload={"item_id": ITEM.id, "item_code": ITEM.code, "qty": "10", "note": None},
        prompt=ledger.build_restock_stage_prompt(ITEM, Decimal("10"), Decimal("18")),
    )
    reply = reply_text_of(message)
    assert "Restock 10 litre cutting_oil" in reply
    assert "bringing it to 18 litre" in reply


# ── apply_use / apply_restock (the actual ledger write) ──────────────────


async def test_apply_use_ledgers_the_transaction():
    from stockping.transactions import TransactionResult

    updated = Item(**{**ITEM.__dict__, "current_qty": Decimal("6")})
    insert = AsyncMock(return_value=TransactionResult(transaction_id=101, item=updated))
    import stockping.handlers.ledger as ledger_module

    orig = ledger_module.insert_transaction
    ledger_module.insert_transaction = insert
    try:
        reply = await ledger.apply_use(
            None, bot=None, worker=WORKER, payload={"item_id": ITEM.id, "qty": "2", "note": "line A"}
        )
    finally:
        ledger_module.insert_transaction = orig

    insert.assert_awaited_once_with(None, item_id=ITEM.id, worker_id=WORKER.id, type="use", qty=Decimal("2"), note="line A")
    assert "2 litre cutting_oil used" in reply
    assert "Remaining: 6 litre" in reply


async def test_apply_restock_ledgers_the_transaction():
    from stockping.transactions import TransactionResult

    updated = Item(**{**ITEM.__dict__, "current_qty": Decimal("18")})
    insert = AsyncMock(return_value=TransactionResult(transaction_id=102, item=updated))
    import stockping.handlers.ledger as ledger_module

    orig = ledger_module.insert_transaction
    ledger_module.insert_transaction = insert
    try:
        reply = await ledger.apply_restock(None, bot=None, worker=WORKER, payload={"item_id": ITEM.id, "qty": "10", "note": None})
    finally:
        ledger_module.insert_transaction = orig

    insert.assert_awaited_once_with(None, item_id=ITEM.id, worker_id=WORKER.id, type="restock", qty=Decimal("10"), note=None)
    assert "10 litre cutting_oil restocked" in reply
    assert "Now: 18 litre" in reply
