"""Handler-level tests for handlers/guided.py — /menu and the guided
(button-driven) workflows introduced in milestone 8. Mocked Update/Context
and patched repo functions, no live DB or Telegram — same approach as
tests/test_confirm.py.

Guided flows never write to the ledger themselves: every flow ends by
calling the existing stage_and_send_confirm helper (handlers/keyboards.py),
which is the exact same handoff typed commands use into handlers/confirm.py.
Those write-path tests already live in tests/test_confirm.py; the tests
here only cover guided.py's own responsibility — routing, state transitions,
and permission checks.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

from stockping.handlers import guided
from stockping.items import Item
from stockping.pending_actions import PendingAction
from stockping.workers import Worker


class FakePool:
    @asynccontextmanager
    async def connection(self):
        yield None


WORKER = Worker(id=1, telegram_id=111, name="Ali", role="worker", is_active=True)
PIC = Worker(id=2, telegram_id=222, name="Sam", role="pic", is_active=True)

ITEM = Item(
    id=7, code="cutting_oil", name="Cutting Oil", unit="litre",
    current_qty=Decimal("8"), reorder_threshold=Decimal("10"), is_active=True,
)


def make_query(data: str, message_id: int = 555):
    message = SimpleNamespace(message_id=message_id, reply_text=AsyncMock(return_value=SimpleNamespace(message_id=999)))
    return SimpleNamespace(data=data, message=message, answer=AsyncMock(), edit_message_text=AsyncMock())


def make_callback_update(query):
    return SimpleNamespace(callback_query=query, effective_chat=SimpleNamespace(id=123))


def make_message(text: str = "", message_id: int = 555):
    return SimpleNamespace(text=text, message_id=message_id, reply_text=AsyncMock(return_value=SimpleNamespace(message_id=999)))


def make_text_update(message):
    return SimpleNamespace(effective_message=message, effective_chat=SimpleNamespace(id=123))


def make_context(worker: Worker | None):
    return SimpleNamespace(
        bot_data={"pool": FakePool(), "config": SimpleNamespace(site_tz=None)},
        user_data={"worker": worker} if worker is not None else {},
        bot=SimpleNamespace(edit_message_text=AsyncMock()),
    )


def pending(flow: str, step: str, prompt_message_id: int = 555, **extra) -> PendingAction:
    payload = {"flow": flow, "step": step, **extra}
    return PendingAction(
        telegram_id=WORKER.telegram_id, action_type="guided", payload=payload,
        prompt="prompt", prompt_message_id=prompt_message_id, created_at=None,
    )


# ── /menu ──────────────────────────────────────────────────────────────


async def test_menu_command_shows_worker_menu_for_a_worker():
    message = SimpleNamespace(reply_text=AsyncMock())
    update = SimpleNamespace(effective_message=message)
    context = make_context(WORKER)

    await guided.menu_command(update, context)

    message.reply_text.assert_awaited_once()
    (text,), kwargs = message.reply_text.call_args
    assert text == guided.MENU_TEXT
    buttons = [b.callback_data for row in kwargs["reply_markup"].inline_keyboard for b in row]
    assert "menu:restock" not in buttons  # PIC-only action hidden from workers
    assert "menu:use" in buttons


async def test_menu_command_shows_pic_menu_for_pic():
    message = SimpleNamespace(reply_text=AsyncMock())
    update = SimpleNamespace(effective_message=message)
    context = make_context(PIC)

    await guided.menu_command(update, context)

    (_, kwargs) = message.reply_text.call_args
    buttons = [b.callback_data for row in kwargs["reply_markup"].inline_keyboard for b in row]
    assert "menu:restock" in buttons
    assert "menu:low" in buttons


async def test_menu_callback_rejects_unregistered_sender():
    query = make_query("menu:use")
    update = make_callback_update(query)
    context = make_context(None)

    await guided.menu_callback(update, context)

    query.answer.assert_awaited_once()
    assert query.answer.call_args.kwargs.get("show_alert") is True
    query.edit_message_text.assert_not_awaited()


async def test_menu_callback_help_uses_shared_help_text():
    query = make_query("menu:help")
    update = make_callback_update(query)
    context = make_context(WORKER)

    await guided.menu_callback(update, context)

    query.edit_message_text.assert_awaited_once_with(guided.build_help_text(WORKER.role))


async def test_menu_callback_low_denies_a_worker():
    query = make_query("menu:low")
    update = make_callback_update(query)
    context = make_context(WORKER)

    await guided.menu_callback(update, context)

    assert query.answer.call_args.kwargs.get("show_alert") is True
    query.edit_message_text.assert_not_awaited()


async def test_menu_callback_restock_denies_a_worker():
    """bot-spec.md's /stock and milestone 8's guided /restock are PIC-only —
    hiding the button from the worker menu isn't enough on its own."""
    query = make_query("menu:restock")
    update = make_callback_update(query)
    context = make_context(WORKER)

    await guided.menu_callback(update, context)

    assert query.answer.call_args.kwargs.get("show_alert") is True
    query.edit_message_text.assert_not_awaited()


async def test_menu_callback_use_starts_the_guided_flow(monkeypatch):
    upsert = AsyncMock()
    monkeypatch.setattr(guided, "upsert_pending_action", upsert)
    monkeypatch.setattr(guided, "set_pending_action_message_id", AsyncMock())
    query = make_query("menu:use")
    update = make_callback_update(query)
    context = make_context(WORKER)

    await guided.menu_callback(update, context)

    upsert.assert_awaited_once()
    assert upsert.call_args.kwargs["payload"] == {"flow": "use", "step": "search"}
    query.edit_message_text.assert_awaited_once()
    (text,), kwargs = query.edit_message_text.call_args
    assert text == guided.SEARCH_PROMPT
    assert kwargs["reply_markup"] is not None


# ── hybrid command wrappers ───────────────────────────────────────────────


async def test_use_command_entry_with_args_calls_the_typed_handler(monkeypatch):
    typed = AsyncMock()
    monkeypatch.setattr(guided, "use_command", typed)
    update = SimpleNamespace()
    context = SimpleNamespace(args=["cutting_oil", "2"])

    await guided.use_command_entry(update, context)

    typed.assert_awaited_once_with(update, context)


async def test_use_command_entry_without_args_starts_guided_flow(monkeypatch):
    upsert = AsyncMock()
    monkeypatch.setattr(guided, "upsert_pending_action", upsert)
    monkeypatch.setattr(guided, "set_pending_action_message_id", AsyncMock())
    message = make_message()
    update = SimpleNamespace(effective_message=message)
    context = make_context(WORKER)
    context.args = []

    await guided.use_command_entry(update, context)

    upsert.assert_awaited_once()
    message.reply_text.assert_awaited_once()


async def test_restock_command_entry_without_args_denies_a_worker(monkeypatch):
    upsert = AsyncMock(side_effect=AssertionError("must not stage a guided restock for a worker"))
    monkeypatch.setattr(guided, "upsert_pending_action", upsert)
    message = make_message()
    update = SimpleNamespace(effective_message=message)
    context = make_context(WORKER)
    context.args = []

    await guided.restock_command_entry(update, context)

    message.reply_text.assert_awaited_once_with(guided.PIC_ONLY_TEXT)


async def test_restock_command_entry_without_args_allows_pic(monkeypatch):
    upsert = AsyncMock()
    monkeypatch.setattr(guided, "upsert_pending_action", upsert)
    monkeypatch.setattr(guided, "set_pending_action_message_id", AsyncMock())
    message = make_message()
    update = SimpleNamespace(effective_message=message)
    context = make_context(PIC)
    context.args = []

    await guided.restock_command_entry(update, context)

    upsert.assert_awaited_once()
    assert upsert.call_args.kwargs["payload"]["flow"] == "restock"


# ── guided_callback: staleness / registration ────────────────────────────


async def test_guided_callback_rejects_unregistered_sender():
    query = make_query("use:item:7")
    update = make_callback_update(query)
    context = make_context(None)

    await guided.guided_callback(update, context)

    assert query.answer.call_args.kwargs.get("show_alert") is True


async def test_guided_callback_expired_when_no_pending_row(monkeypatch):
    monkeypatch.setattr(guided, "get_pending_action", AsyncMock(return_value=None))
    query = make_query("use:item:7")
    update = make_callback_update(query)
    context = make_context(WORKER)

    await guided.guided_callback(update, context)

    query.edit_message_text.assert_awaited_once_with(guided.GUIDED_EXPIRED_TEXT)


async def test_guided_callback_expired_on_stale_message_id(monkeypatch):
    row = pending("use", "pick", prompt_message_id=1, candidate_ids=[7])
    monkeypatch.setattr(guided, "get_pending_action", AsyncMock(return_value=row))
    query = make_query("use:item:7", message_id=2)
    update = make_callback_update(query)
    context = make_context(WORKER)

    await guided.guided_callback(update, context)

    query.edit_message_text.assert_awaited_once_with(guided.GUIDED_EXPIRED_TEXT)


# ── guided_callback: cancel ───────────────────────────────────────────────


async def test_guided_callback_cancel_clears_state_and_creates_no_transaction(monkeypatch):
    row = pending("use", "qty")
    monkeypatch.setattr(guided, "get_pending_action", AsyncMock(return_value=row))
    claim = AsyncMock()
    monkeypatch.setattr(guided, "claim_pending_action", claim)
    stage = AsyncMock(side_effect=AssertionError("cancel must never stage a confirm"))
    monkeypatch.setattr(guided, "stage_and_send_confirm", stage)
    query = make_query("use:cancel")
    update = make_callback_update(query)
    context = make_context(WORKER)

    await guided.guided_callback(update, context)

    claim.assert_awaited_once()
    query.edit_message_text.assert_awaited_once_with(guided.USE_CANCELLED_TEXT)


async def test_guided_callback_search_again_cancel_uses_the_flow_from_pending_row(monkeypatch):
    row = pending("report", "search")
    monkeypatch.setattr(guided, "get_pending_action", AsyncMock(return_value=row))
    claim = AsyncMock()
    monkeypatch.setattr(guided, "claim_pending_action", claim)
    query = make_query("search:cancel")
    update = make_callback_update(query)
    context = make_context(WORKER)

    await guided.guided_callback(update, context)

    query.edit_message_text.assert_awaited_once_with(guided.REPORT_CANCELLED_TEXT)


# ── guided_callback: report type -> search ───────────────────────────────


async def test_guided_callback_report_type_selection_moves_to_search_step(monkeypatch):
    row = pending("report", "report_type")
    monkeypatch.setattr(guided, "get_pending_action", AsyncMock(return_value=row))
    upsert = AsyncMock()
    monkeypatch.setattr(guided, "upsert_pending_action", upsert)
    query = make_query("report:type:damaged")
    update = make_callback_update(query)
    context = make_context(WORKER)

    await guided.guided_callback(update, context)

    assert upsert.call_args.kwargs["payload"]["report_type"] == "damage"
    assert upsert.call_args.kwargs["payload"]["step"] == "search"
    query.edit_message_text.assert_awaited_once_with(guided.SEARCH_PROMPT, reply_markup=upsert.call_args.kwargs.get("reply_markup") or query.edit_message_text.call_args.kwargs.get("reply_markup"))


# ── guided_callback: item pick ────────────────────────────────────────────


async def test_guided_callback_item_pick_with_id_not_offered_shows_item_gone(monkeypatch):
    row = pending("use", "pick", candidate_ids=[1, 2])
    monkeypatch.setattr(guided, "get_pending_action", AsyncMock(return_value=row))
    get_item = AsyncMock(side_effect=AssertionError("must not fetch an id that was never offered"))
    monkeypatch.setattr(guided, "get_item_by_id", get_item)
    query = make_query("use:item:999")
    update = make_callback_update(query)
    context = make_context(WORKER)

    await guided.guided_callback(update, context)

    query.edit_message_text.assert_awaited_once_with(guided.ITEM_GONE_TEXT)


async def test_guided_callback_item_pick_moves_to_qty_step(monkeypatch):
    row = pending("use", "pick", candidate_ids=[7])
    monkeypatch.setattr(guided, "get_pending_action", AsyncMock(return_value=row))
    monkeypatch.setattr(guided, "get_item_by_id", AsyncMock(return_value=ITEM))
    upsert = AsyncMock()
    monkeypatch.setattr(guided, "upsert_pending_action", upsert)
    query = make_query("use:item:7")
    update = make_callback_update(query)
    context = make_context(WORKER)

    await guided.guided_callback(update, context)

    assert upsert.call_args.kwargs["payload"]["step"] == "qty"
    assert upsert.call_args.kwargs["payload"]["item_id"] == 7
    query.edit_message_text.assert_awaited_once()


async def test_guided_callback_item_pick_for_stock_flow_shows_detail_and_ends(monkeypatch):
    row = pending("stock", "pick", candidate_ids=[7])
    monkeypatch.setattr(guided, "get_pending_action", AsyncMock(return_value=row))
    monkeypatch.setattr(guided, "get_item_by_id", AsyncMock(return_value=ITEM))
    monkeypatch.setattr(guided, "get_recent_transactions_for_item", AsyncMock(return_value=[]))
    claim = AsyncMock()
    monkeypatch.setattr(guided, "claim_pending_action", claim)
    query = make_query("stock:item:7")
    update = make_callback_update(query)
    context = make_context(PIC)

    await guided.guided_callback(update, context)

    claim.assert_awaited_once()
    query.edit_message_text.assert_awaited_once()
    (text,), _ = query.edit_message_text.call_args
    assert "cutting_oil" in text


# ── guided_callback: qty step ─────────────────────────────────────────────


async def test_guided_callback_qty_button_moves_to_note_step(monkeypatch):
    row = pending("use", "qty", item_id=7, item_code="cutting_oil")
    monkeypatch.setattr(guided, "get_pending_action", AsyncMock(return_value=row))
    upsert = AsyncMock()
    monkeypatch.setattr(guided, "upsert_pending_action", upsert)
    query = make_query("use:qty:2")
    update = make_callback_update(query)
    context = make_context(WORKER)

    await guided.guided_callback(update, context)

    assert upsert.call_args.kwargs["payload"]["step"] == "note"
    assert upsert.call_args.kwargs["payload"]["qty"] == "2"
    query.edit_message_text.assert_awaited_once_with(guided.NOTE_PROMPT, reply_markup=query.edit_message_text.call_args.kwargs["reply_markup"])


async def test_guided_callback_qty_other_moves_to_free_text_step(monkeypatch):
    row = pending("use", "qty", item_id=7, item_code="cutting_oil")
    monkeypatch.setattr(guided, "get_pending_action", AsyncMock(return_value=row))
    upsert = AsyncMock()
    monkeypatch.setattr(guided, "upsert_pending_action", upsert)
    query = make_query("use:qty:other")
    update = make_callback_update(query)
    context = make_context(WORKER)

    await guided.guided_callback(update, context)

    assert upsert.call_args.kwargs["payload"]["step"] == "qty_text"
    query.edit_message_text.assert_awaited_once_with(guided.QTY_TEXT_PROMPT, reply_markup=query.edit_message_text.call_args.kwargs["reply_markup"])


# ── guided_callback: note skip -> finalize ───────────────────────────────


async def test_guided_callback_note_skip_finalizes_exactly_once(monkeypatch):
    row = pending("use", "note", item_id=7, item_code="cutting_oil", qty="2")
    monkeypatch.setattr(guided, "get_pending_action", AsyncMock(return_value=row))
    monkeypatch.setattr(guided, "get_item_by_id", AsyncMock(return_value=ITEM))
    stage = AsyncMock()
    monkeypatch.setattr(guided, "stage_and_send_confirm", stage)
    query = make_query("use:note:skip")
    update = make_callback_update(query)
    context = make_context(WORKER)

    await guided.guided_callback(update, context)

    stage.assert_awaited_once()
    assert stage.call_args.kwargs["action_type"] == "use"
    assert stage.call_args.kwargs["payload"] == {"item_id": 7, "item_code": "cutting_oil", "qty": "2", "note": None}


# ── guided_text_reply ──────────────────────────────────────────────────────


async def test_guided_text_reply_returns_false_when_no_pending_guided_row(monkeypatch):
    monkeypatch.setattr(guided, "get_pending_action", AsyncMock(return_value=None))
    message = make_message("cutting oil")
    update = make_text_update(message)
    context = make_context(WORKER)

    handled = await guided.guided_text_reply(update, context)

    assert handled is False
    message.reply_text.assert_not_awaited()


async def test_guided_text_reply_search_step_with_results_shows_picker(monkeypatch):
    row = pending("use", "search")
    monkeypatch.setattr(guided, "get_pending_action", AsyncMock(return_value=row))
    monkeypatch.setattr(guided, "search_items", AsyncMock(return_value=[ITEM]))
    upsert = AsyncMock()
    monkeypatch.setattr(guided, "upsert_pending_action", upsert)
    message = make_message("cutting oil")
    update = make_text_update(message)
    context = make_context(WORKER)

    handled = await guided.guided_text_reply(update, context)

    assert handled is True
    assert upsert.call_args.kwargs["payload"]["step"] == "pick"
    assert upsert.call_args.kwargs["payload"]["candidate_ids"] == [7]
    message.reply_text.assert_awaited_once()


async def test_guided_text_reply_search_step_with_no_results_offers_search_again(monkeypatch):
    row = pending("use", "search")
    monkeypatch.setattr(guided, "get_pending_action", AsyncMock(return_value=row))
    monkeypatch.setattr(guided, "search_items", AsyncMock(return_value=[]))
    stamp = AsyncMock()
    monkeypatch.setattr(guided, "set_pending_action_message_id", stamp)
    message = make_message("zzz_nothing")  # reply_text returns message_id=999
    update = make_text_update(message)
    context = make_context(WORKER)

    handled = await guided.guided_text_reply(update, context)

    assert handled is True
    message.reply_text.assert_awaited_once()
    (text,), kwargs = message.reply_text.call_args
    assert "zzz_nothing" in text
    assert kwargs["reply_markup"] is not None
    # Audit C3: the Search Again / Cancel buttons live on the *new* message,
    # so it must become the row's prompt_message_id or they read as stale.
    stamp.assert_awaited_once_with(None, WORKER.telegram_id, 999)


async def test_no_results_buttons_are_accepted_after_the_new_message_is_stamped(monkeypatch):
    """End-to-end over the two handlers, with an in-memory pending row: the
    no-results message's Cancel button must actually cancel, not answer
    "expired" (audit C3 — the old test only passed because the mocked ids
    happened to coincide)."""
    row = {"current": pending("use", "search", prompt_message_id=555)}

    async def get_pending(conn, telegram_id):
        return row["current"]

    async def stamp(conn, telegram_id, message_id):
        row["current"] = PendingAction(**{**row["current"].__dict__, "prompt_message_id": message_id})

    monkeypatch.setattr(guided, "get_pending_action", get_pending)
    monkeypatch.setattr(guided, "set_pending_action_message_id", stamp)
    monkeypatch.setattr(guided, "search_items", AsyncMock(return_value=[]))
    claim = AsyncMock()
    monkeypatch.setattr(guided, "claim_pending_action", claim)
    context = make_context(WORKER)

    await guided.guided_text_reply(make_text_update(make_message("zzz")), context)  # sends msg 999
    query = make_query("search:cancel", message_id=999)
    await guided.guided_callback(make_callback_update(query), context)

    claim.assert_awaited_once()
    query.edit_message_text.assert_awaited_once_with(guided.USE_CANCELLED_TEXT)


async def test_guided_text_reply_ambiguous_search_never_auto_selects(monkeypatch):
    """Multiple candidates must always require an explicit tap — the text
    reply only ever stages a picker, never a confirm."""
    row = pending("use", "search")
    monkeypatch.setattr(guided, "get_pending_action", AsyncMock(return_value=row))
    other = Item(id=8, code="cutting_wax", name="Cutting Wax", unit="litre", current_qty=Decimal("3"), reorder_threshold=Decimal("1"), is_active=True)
    monkeypatch.setattr(guided, "search_items", AsyncMock(return_value=[ITEM, other]))
    stage = AsyncMock(side_effect=AssertionError("must not auto-confirm an ambiguous search"))
    monkeypatch.setattr(guided, "stage_and_send_confirm", stage)
    upsert = AsyncMock()
    monkeypatch.setattr(guided, "upsert_pending_action", upsert)
    message = make_message("cutting")
    update = make_text_update(message)
    context = make_context(WORKER)

    await guided.guided_text_reply(update, context)

    assert upsert.call_args.kwargs["payload"]["step"] == "pick"
    stage.assert_not_awaited()


async def test_guided_text_reply_qty_text_step_parses_a_valid_quantity(monkeypatch):
    row = pending("use", "qty_text", item_id=7, item_code="cutting_oil")
    monkeypatch.setattr(guided, "get_pending_action", AsyncMock(return_value=row))
    upsert = AsyncMock()
    monkeypatch.setattr(guided, "upsert_pending_action", upsert)
    message = make_message("4")
    update = make_text_update(message)
    context = make_context(WORKER)

    handled = await guided.guided_text_reply(update, context)

    assert handled is True
    assert upsert.call_args.kwargs["payload"]["step"] == "note"
    assert upsert.call_args.kwargs["payload"]["qty"] == "4"
    context.bot.edit_message_text.assert_awaited_once()


async def test_guided_text_reply_qty_text_step_rejects_non_numeric_input(monkeypatch):
    row = pending("use", "qty_text", item_id=7, item_code="cutting_oil")
    monkeypatch.setattr(guided, "get_pending_action", AsyncMock(return_value=row))
    upsert = AsyncMock(side_effect=AssertionError("must not advance on invalid qty"))
    monkeypatch.setattr(guided, "upsert_pending_action", upsert)
    message = make_message("banana")
    update = make_text_update(message)
    context = make_context(WORKER)

    handled = await guided.guided_text_reply(update, context)

    assert handled is True
    message.reply_text.assert_awaited_once_with(guided.QTY_NOT_NUMERIC_TEXT)


async def test_guided_text_reply_note_step_finalizes_with_the_typed_note(monkeypatch):
    row = pending("use", "note", item_id=7, item_code="cutting_oil", qty="2")
    monkeypatch.setattr(guided, "get_pending_action", AsyncMock(return_value=row))
    monkeypatch.setattr(guided, "get_item_by_id", AsyncMock(return_value=ITEM))
    stage = AsyncMock()
    monkeypatch.setattr(guided, "stage_and_send_confirm", stage)
    message = make_message("for the CNC job")
    update = make_text_update(message)
    context = make_context(WORKER)

    handled = await guided.guided_text_reply(update, context)

    assert handled is True
    stage.assert_awaited_once()
    assert stage.call_args.kwargs["payload"]["note"] == "for the CNC job"


# ── _finalize: permission + staleness ────────────────────────────────────


async def test_finalize_denies_restock_for_a_non_pic_worker(monkeypatch):
    claim = AsyncMock()
    monkeypatch.setattr(guided, "claim_pending_action", claim)
    stage = AsyncMock(side_effect=AssertionError("must not stage a restock confirm for a worker"))
    monkeypatch.setattr(guided, "stage_and_send_confirm", stage)
    row = pending("restock", "note", item_id=7, item_code="cutting_oil", qty="10")
    message = SimpleNamespace(reply_text=AsyncMock())

    await guided._finalize(None, message, worker=WORKER, pending=row, note=None)

    claim.assert_awaited_once()
    message.reply_text.assert_awaited_once_with(guided.PIC_ONLY_TEXT)
    stage.assert_not_awaited()


async def test_finalize_shows_item_gone_when_item_was_deactivated_mid_flow(monkeypatch):
    monkeypatch.setattr(guided, "get_item_by_id", AsyncMock(return_value=None))
    claim = AsyncMock()
    monkeypatch.setattr(guided, "claim_pending_action", claim)
    row = pending("use", "note", item_id=7, item_code="cutting_oil", qty="2")
    message = SimpleNamespace(reply_text=AsyncMock())

    await guided._finalize(None, message, worker=WORKER, pending=row, note=None)

    claim.assert_awaited_once()
    message.reply_text.assert_awaited_once_with(guided.ITEM_GONE_TEXT)


async def test_finalize_builds_the_report_payload_with_type(monkeypatch):
    monkeypatch.setattr(guided, "get_item_by_id", AsyncMock(return_value=ITEM))
    stage = AsyncMock()
    monkeypatch.setattr(guided, "stage_and_send_confirm", stage)
    row = pending("report", "note", item_id=7, item_code="cutting_oil", qty="1", report_type="damage")
    message = SimpleNamespace(reply_text=AsyncMock())

    await guided._finalize(None, message, worker=WORKER, pending=row, note="dropped it")

    stage.assert_awaited_once()
    assert stage.call_args.kwargs["action_type"] == "report"
    assert stage.call_args.kwargs["payload"] == {
        "item_id": 7, "item_code": "cutting_oil", "qty": "1", "note": "dropped it", "type": "damage",
    }
