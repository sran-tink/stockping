"""Handler-level tests for the PIC command set — mocked Update/Context and
patched repo functions, no live DB or Telegram. Same approach as
tests/test_ledger_async_handlers.py and tests/test_reports_async_handlers.py.

`/low`, `/stock`, `/digest` are unchanged (read-only, no confirmation).
Since milestone 7, `/additem`, `/setthreshold`, `/adduser`, `/count` stage
a pending_actions row instead of writing directly — the actual write
(apply_additem/apply_setthreshold/apply_adduser/apply_count) is tested
here too, since they don't depend on confirm.py.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

from stockping.handlers import keyboards, pic
from stockping.items import Item, ItemMatch
from stockping.transactions import TransactionResult
from stockping.workers import Worker


class FakePool:
    @asynccontextmanager
    async def connection(self):
        yield None


def make_message(text: str = ""):
    return SimpleNamespace(text=text, reply_text=AsyncMock(return_value=SimpleNamespace(message_id=555)))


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


def patch_staging(monkeypatch):
    upsert = AsyncMock()
    set_msg_id = AsyncMock()
    monkeypatch.setattr(keyboards, "upsert_pending_action", upsert)
    monkeypatch.setattr(keyboards, "set_pending_action_message_id", set_msg_id)
    return upsert, set_msg_id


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


# ── /additem (stage only) ─────────────────────────────────────────────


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


async def test_additem_command_rejects_a_duplicate_code_at_stage_time(monkeypatch):
    monkeypatch.setattr(pic, "item_code_exists", AsyncMock(return_value=True))
    upsert, _ = patch_staging(monkeypatch)
    message = make_message()
    update = make_update(message)
    context = make_context(PIC, args=["cutting_oil", "litre", "10", "Cutting", "Oil"])

    await pic.additem_command(update, context)

    assert "already exists" in reply_text_of(message)
    upsert.assert_not_awaited()


async def test_additem_command_stages_a_confirmation(monkeypatch):
    monkeypatch.setattr(pic, "item_code_exists", AsyncMock(return_value=False))
    upsert, _ = patch_staging(monkeypatch)
    message = make_message()
    update = make_update(message)
    context = make_context(PIC, args=["cutting_oil", "litre", "10", "Cutting", "Oil"])

    await pic.additem_command(update, context)

    upsert.assert_awaited_once_with(
        None, telegram_id=PIC.telegram_id, action_type="additem",
        payload={"code": "cutting_oil", "unit": "litre", "threshold": "10", "name": "Cutting Oil"},
        prompt=pic.build_additem_stage_prompt("cutting_oil", "litre", Decimal("10"), "Cutting Oil"),
    )
    assert "Add cutting_oil" in reply_text_of(message)


async def test_additem_command_accepts_none_for_no_low_stock_alert(monkeypatch):
    monkeypatch.setattr(pic, "item_code_exists", AsyncMock(return_value=False))
    upsert, _ = patch_staging(monkeypatch)
    message = make_message()
    update = make_update(message)
    context = make_context(PIC, args=["hammer", "pcs", "none", "Hammer"])

    await pic.additem_command(update, context)

    upsert.assert_awaited_once_with(
        None, telegram_id=PIC.telegram_id, action_type="additem",
        payload={"code": "hammer", "unit": "pcs", "threshold": None, "name": "Hammer"},
        prompt=pic.build_additem_stage_prompt("hammer", "pcs", None, "Hammer"),
    )
    assert "no low-stock alert" in reply_text_of(message)


# ── /setthreshold (stage only) ────────────────────────────────────────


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


async def test_setthreshold_command_accepts_none_to_disable_the_alert(monkeypatch):
    monkeypatch.setattr(pic, "resolve_item", AsyncMock(return_value=ItemMatch(item=ITEM)))
    upsert, _ = patch_staging(monkeypatch)
    message = make_message()
    update = make_update(message)
    context = make_context(PIC, args=["cutting_oil", "none"])

    await pic.setthreshold_command(update, context)

    upsert.assert_awaited_once_with(
        None, telegram_id=PIC.telegram_id, action_type="setthreshold",
        payload={"item_id": ITEM.id, "item_code": ITEM.code, "threshold": None},
        prompt=pic.build_setthreshold_stage_prompt(ITEM, None),
    )
    assert "Turn off the low-stock alert" in reply_text_of(message)


async def test_setthreshold_command_stages_a_confirmation(monkeypatch):
    monkeypatch.setattr(pic, "resolve_item", AsyncMock(return_value=ItemMatch(item=ITEM)))
    upsert, _ = patch_staging(monkeypatch)
    message = make_message()
    update = make_update(message)
    context = make_context(PIC, args=["cutting_oil", "5"])

    await pic.setthreshold_command(update, context)

    upsert.assert_awaited_once_with(
        None, telegram_id=PIC.telegram_id, action_type="setthreshold",
        payload={"item_id": ITEM.id, "item_code": ITEM.code, "threshold": "5"},
        prompt=pic.build_setthreshold_stage_prompt(ITEM, Decimal("5")),
    )
    assert "threshold to 5" in reply_text_of(message)


# ── /adduser (stage only) ──────────────────────────────────────────────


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


async def test_adduser_command_rejects_a_second_active_pic_at_stage_time(monkeypatch):
    existing_pic = Worker(id=5, telegram_id=555, name="Existing", role="pic", is_active=True)
    monkeypatch.setattr(pic, "get_active_pic", AsyncMock(return_value=existing_pic))
    upsert, _ = patch_staging(monkeypatch)
    message = make_message()
    update = make_update(message)
    context = make_context(PIC, args=["123456789", "New", "Pic", "pic"])

    await pic.adduser_command(update, context)

    assert "Existing" in reply_text_of(message)
    upsert.assert_not_awaited()


async def test_adduser_command_rejects_an_already_registered_telegram_id_at_stage_time(monkeypatch):
    monkeypatch.setattr(pic, "telegram_id_exists", AsyncMock(return_value=True))
    upsert, _ = patch_staging(monkeypatch)
    message = make_message()
    update = make_update(message)
    context = make_context(PIC, args=["123456789", "Ali", "worker"])

    await pic.adduser_command(update, context)

    assert "already registered" in reply_text_of(message)
    upsert.assert_not_awaited()


async def test_adduser_command_stages_a_confirmation(monkeypatch):
    monkeypatch.setattr(pic, "telegram_id_exists", AsyncMock(return_value=False))
    upsert, _ = patch_staging(monkeypatch)
    message = make_message()
    update = make_update(message)
    context = make_context(PIC, args=["123456789", "Ali", "Bin", "Ahmad", "worker"])

    await pic.adduser_command(update, context)

    upsert.assert_awaited_once_with(
        None, telegram_id=PIC.telegram_id, action_type="adduser",
        payload={"target_telegram_id": 123456789, "name": "Ali Bin Ahmad", "role": "worker"},
        prompt=pic.build_adduser_stage_prompt(123456789, "Ali Bin Ahmad", "worker"),
    )
    assert "Add Ali Bin Ahmad" in reply_text_of(message)


# ── /count (stage only) ────────────────────────────────────────────────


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


async def test_count_command_stages_a_confirmation(monkeypatch):
    monkeypatch.setattr(pic, "resolve_item", AsyncMock(return_value=ItemMatch(item=ITEM)))
    upsert, _ = patch_staging(monkeypatch)
    message = make_message()
    update = make_update(message)
    context = make_context(PIC, args=["cutting_oil", "11"])

    await pic.count_command(update, context)

    upsert.assert_awaited_once_with(
        None, telegram_id=PIC.telegram_id, action_type="count",
        payload={"item_id": ITEM.id, "item_code": ITEM.code, "actual_qty": "11"},
        prompt=pic.build_count_stage_prompt(ITEM, Decimal("11")),
    )


async def test_count_command_db_error_replies_generic_message(monkeypatch):
    monkeypatch.setattr(pic, "resolve_item", AsyncMock(side_effect=RuntimeError("boom")))
    message = make_message()
    update = make_update(message)
    context = make_context(PIC, args=["cutting_oil", "11"])

    await pic.count_command(update, context)  # must not raise

    assert reply_text_of(message) == pic.DB_ERROR_TEXT


# ── apply_additem / apply_setthreshold / apply_adduser / apply_count ────


async def test_apply_additem_creates_the_item(monkeypatch):
    monkeypatch.setattr(pic, "item_code_exists", AsyncMock(return_value=False))
    monkeypatch.setattr(pic, "insert_item", AsyncMock(return_value=ITEM))

    reply = await pic.apply_additem(
        None, bot=None, worker=PIC, payload={"code": "cutting_oil", "unit": "litre", "threshold": "10", "name": "Cutting Oil"}
    )

    assert "✅ Added cutting_oil" in reply


async def test_apply_additem_rechecks_duplicate_code_toctou(monkeypatch):
    """Regression test: the staging handler already checked item_code_exists,
    but apply must re-check — another /additem for the same code could have
    been staged and confirmed in between."""
    monkeypatch.setattr(pic, "item_code_exists", AsyncMock(return_value=True))
    insert = AsyncMock(side_effect=AssertionError("must not insert a duplicate code"))
    monkeypatch.setattr(pic, "insert_item", insert)

    reply = await pic.apply_additem(
        None, bot=None, worker=PIC, payload={"code": "cutting_oil", "unit": "litre", "threshold": "10", "name": "Cutting Oil"}
    )

    assert "already exists" in reply
    insert.assert_not_awaited()


async def test_apply_additem_with_none_threshold_creates_an_item_with_no_alert(monkeypatch):
    no_threshold_item = Item(**{**ITEM.__dict__, "reorder_threshold": None})
    monkeypatch.setattr(pic, "item_code_exists", AsyncMock(return_value=False))
    insert = AsyncMock(return_value=no_threshold_item)
    monkeypatch.setattr(pic, "insert_item", insert)

    reply = await pic.apply_additem(
        None, bot=None, worker=PIC, payload={"code": "hammer", "unit": "pcs", "threshold": None, "name": "Hammer"}
    )

    insert.assert_awaited_once_with(None, code="hammer", name="Hammer", unit="pcs", reorder_threshold=None)
    assert "no low-stock alert" in reply


async def test_apply_setthreshold_updates_the_threshold(monkeypatch):
    updated = Item(**{**ITEM.__dict__, "reorder_threshold": Decimal("5")})
    update_fn = AsyncMock(return_value=updated)
    monkeypatch.setattr(pic, "update_item_threshold", update_fn)

    reply = await pic.apply_setthreshold(None, bot=None, worker=PIC, payload={"item_id": ITEM.id, "threshold": "5"})

    update_fn.assert_awaited_once_with(None, ITEM.id, Decimal("5"))
    assert "threshold set to 5" in reply


async def test_apply_setthreshold_with_none_disables_the_alert(monkeypatch):
    updated = Item(**{**ITEM.__dict__, "reorder_threshold": None})
    update_fn = AsyncMock(return_value=updated)
    monkeypatch.setattr(pic, "update_item_threshold", update_fn)

    reply = await pic.apply_setthreshold(None, bot=None, worker=PIC, payload={"item_id": ITEM.id, "threshold": None})

    update_fn.assert_awaited_once_with(None, ITEM.id, None)
    assert "low-stock alert is now off" in reply


async def test_apply_setthreshold_item_gone_replies_gracefully(monkeypatch):
    monkeypatch.setattr(pic, "update_item_threshold", AsyncMock(return_value=None))

    reply = await pic.apply_setthreshold(None, bot=None, worker=PIC, payload={"item_id": 999999, "threshold": "5"})

    assert "no longer exists" in reply


async def test_apply_adduser_creates_the_worker(monkeypatch):
    monkeypatch.setattr(pic, "get_active_pic", AsyncMock(return_value=None))
    monkeypatch.setattr(pic, "telegram_id_exists", AsyncMock(return_value=False))
    new_worker = Worker(id=9, telegram_id=123456789, name="Ali Bin Ahmad", role="worker", is_active=True)
    monkeypatch.setattr(pic, "insert_worker", AsyncMock(return_value=new_worker))

    reply = await pic.apply_adduser(
        None, bot=None, worker=PIC, payload={"target_telegram_id": 123456789, "name": "Ali Bin Ahmad", "role": "worker"}
    )

    assert reply == "✅ Added Ali Bin Ahmad as worker (ID 123456789)."


async def test_apply_adduser_rechecks_duplicate_id_toctou(monkeypatch):
    monkeypatch.setattr(pic, "get_active_pic", AsyncMock(return_value=None))
    monkeypatch.setattr(pic, "telegram_id_exists", AsyncMock(return_value=True))
    insert = AsyncMock(side_effect=AssertionError("must not insert a duplicate telegram_id"))
    monkeypatch.setattr(pic, "insert_worker", insert)

    reply = await pic.apply_adduser(
        None, bot=None, worker=PIC, payload={"target_telegram_id": 123456789, "name": "Ali", "role": "worker"}
    )

    assert "already registered" in reply
    insert.assert_not_awaited()


async def test_apply_adduser_rechecks_second_pic_toctou(monkeypatch):
    existing_pic = Worker(id=5, telegram_id=555, name="Existing", role="pic", is_active=True)
    monkeypatch.setattr(pic, "get_active_pic", AsyncMock(return_value=existing_pic))
    insert = AsyncMock(side_effect=AssertionError("must not insert a second active pic"))
    monkeypatch.setattr(pic, "insert_worker", insert)

    reply = await pic.apply_adduser(
        None, bot=None, worker=PIC, payload={"target_telegram_id": 123456789, "name": "New Pic", "role": "pic"}
    )

    assert "Existing" in reply
    insert.assert_not_awaited()


class FakeCursor:
    """Enough of a psycopg AsyncCursor's interface for apply_count's raw
    `SELECT ... WHERE id = %s` to run under `async with conn.cursor() as cur`."""

    def __init__(self, fetchone_result):
        self.execute = AsyncMock()
        self.fetchone = AsyncMock(return_value=fetchone_result)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False


def make_fake_conn(fetchone_result):
    return SimpleNamespace(cursor=lambda: FakeCursor(fetchone_result))


async def test_apply_count_records_an_increase_as_adjustment_up():
    conn = make_fake_conn({**ITEM.__dict__})

    updated = Item(**{**ITEM.__dict__, "current_qty": Decimal("11")})
    insert = AsyncMock(return_value=TransactionResult(transaction_id=1, item=updated))
    import stockping.handlers.pic as pic_module

    orig = pic_module.insert_transaction
    pic_module.insert_transaction = insert
    try:
        reply = await pic.apply_count(conn, bot=None, worker=PIC, payload={"item_id": ITEM.id, "actual_qty": "11"})
    finally:
        pic_module.insert_transaction = orig

    insert.assert_awaited_once_with(conn, item_id=ITEM.id, worker_id=PIC.id, type="adjustment_up", qty=Decimal("3"), note="physical count")
    assert reply == "✅ Count recorded: cutting_oil was 8, now 11 litre (+3)."


async def test_apply_count_recomputes_delta_from_live_current_qty_not_a_staged_value():
    """Regression test for the TOCTOU fix: the payload only ever carries
    actual_qty, never a precomputed delta — apply_count must recompute the
    delta from the item's live current_qty (as if a /use had landed during
    the confirm window), not from whatever current_qty looked like at
    stage time."""
    conn = make_fake_conn({**ITEM.__dict__, "current_qty": Decimal("3")})  # dropped from 8 to 3 since staging

    updated = Item(**{**ITEM.__dict__, "current_qty": Decimal("11")})
    insert = AsyncMock(return_value=TransactionResult(transaction_id=1, item=updated))
    import stockping.handlers.pic as pic_module

    orig = pic_module.insert_transaction
    pic_module.insert_transaction = insert
    try:
        # Staged when current_qty was (conceptually) 8, but live is now 3.
        await pic.apply_count(conn, bot=None, worker=PIC, payload={"item_id": ITEM.id, "actual_qty": "11"})
    finally:
        pic_module.insert_transaction = orig

    # delta must be 11 - 3 = 8, not 11 - 8 = 3.
    insert.assert_awaited_once_with(conn, item_id=ITEM.id, worker_id=PIC.id, type="adjustment_up", qty=Decimal("8"), note="physical count")


async def test_apply_count_no_change_skips_the_ledger():
    conn = make_fake_conn({**ITEM.__dict__})

    insert = AsyncMock(side_effect=AssertionError("must not ledger a no-op count"))
    import stockping.handlers.pic as pic_module

    orig = pic_module.insert_transaction
    pic_module.insert_transaction = insert
    try:
        reply = await pic.apply_count(conn, bot=None, worker=PIC, payload={"item_id": ITEM.id, "actual_qty": "8"})
    finally:
        pic_module.insert_transaction = orig

    insert.assert_not_awaited()
    assert reply == "✅ cutting_oil already matches: 8 litre. No change made."


async def test_apply_count_item_gone_replies_gracefully():
    conn = make_fake_conn(None)

    reply = await pic.apply_count(conn, bot=None, worker=PIC, payload={"item_id": 999999, "actual_qty": "11"})

    assert "no longer exists" in reply
