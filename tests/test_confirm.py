"""Handler-level tests for confirm_callback (the inline Yes/No/pick
button handler) and confirmation_reply (the relocated, now dispatch-table
driven plain-text Y/N fallback) — mocked Update/Context and patched repo
functions, no live DB or Telegram. Same approach as
tests/test_ledger_async_handlers.py.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

from stockping.handlers import confirm
from stockping.items import Item, ItemMatch
from stockping.pending_actions import PendingAction
from stockping.workers import Worker


class FakePool:
    @asynccontextmanager
    async def connection(self):
        yield None


WORKER = Worker(id=1, telegram_id=111, name="Ali", role="worker", is_active=True)


def make_query(data: str, message_id: int = 555):
    message = SimpleNamespace(message_id=message_id)
    return SimpleNamespace(data=data, message=message, answer=AsyncMock(), edit_message_text=AsyncMock())


def make_update(query):
    return SimpleNamespace(callback_query=query)


def make_context(worker: Worker | None):
    return SimpleNamespace(
        bot_data={"pool": FakePool()},
        user_data={"worker": worker} if worker is not None else {},
        bot=SimpleNamespace(),
    )


def pending(action_type: str, payload: dict, prompt_message_id: int | None = 555) -> PendingAction:
    return PendingAction(
        telegram_id=WORKER.telegram_id, action_type=action_type, payload=payload,
        prompt="prompt", prompt_message_id=prompt_message_id, created_at=None,
    )


# ── confirm_callback: registration ───────────────────────────────────────


async def test_confirm_callback_rejects_when_worker_is_none(monkeypatch):
    query = make_query("confirm:yes")
    update = make_update(query)
    context = make_context(None)

    await confirm.confirm_callback(update, context)

    query.answer.assert_awaited_once()
    args, kwargs = query.answer.call_args
    assert kwargs.get("show_alert") is True
    query.edit_message_text.assert_not_awaited()


# ── confirm_callback: confirm:yes / confirm:no ──────────────────────────


async def test_confirm_yes_dispatches_to_the_matching_apply_function(monkeypatch):
    claimed = pending("use", {"item_id": 7, "qty": "2", "note": None})
    monkeypatch.setattr(confirm, "claim_pending_action", AsyncMock(return_value=claimed))
    apply_use = AsyncMock(return_value="✅ Recorded: 2 litre cutting_oil used. Remaining: 6 litre.")
    monkeypatch.setitem(confirm._APPLY_FNS, "use", apply_use)
    query = make_query("confirm:yes")
    update = make_update(query)
    context = make_context(WORKER)

    await confirm.confirm_callback(update, context)

    apply_use.assert_awaited_once_with(None, bot=context.bot, worker=WORKER, payload=claimed.payload)
    query.answer.assert_awaited_once()
    query.edit_message_text.assert_awaited_once_with("✅ Recorded: 2 litre cutting_oil used. Remaining: 6 litre.")


async def test_confirm_no_cancels_without_calling_any_apply_function(monkeypatch):
    claimed = pending("restock", {"item_id": 7, "qty": "10", "note": None})
    monkeypatch.setattr(confirm, "claim_pending_action", AsyncMock(return_value=claimed))
    apply_restock = AsyncMock(side_effect=AssertionError("must not apply on No"))
    monkeypatch.setitem(confirm._APPLY_FNS, "restock", apply_restock)
    query = make_query("confirm:no")
    update = make_update(query)
    context = make_context(WORKER)

    await confirm.confirm_callback(update, context)

    apply_restock.assert_not_awaited()
    query.edit_message_text.assert_awaited_once_with(confirm._CANCELLED_TEXT_BY_ACTION["restock"])


async def test_confirm_yes_with_no_pending_row_shows_expired_as_a_toast_only(monkeypatch):
    monkeypatch.setattr(confirm, "claim_pending_action", AsyncMock(return_value=None))
    query = make_query("confirm:yes")
    update = make_update(query)
    context = make_context(WORKER)

    await confirm.confirm_callback(update, context)

    query.answer.assert_awaited_once_with(confirm.EXPIRED_TEXT)
    query.edit_message_text.assert_not_awaited()


async def test_double_tapped_yes_applies_once_and_keeps_the_success_message(monkeypatch):
    """Regression test for audit C4: the second tap of a double-tap claims
    nothing. It used to overwrite the first tap's "✅ Recorded…" with
    "expired or already used", making a successful write look failed."""
    claimed = pending("use", {"item_id": 7, "qty": "2", "note": None})
    monkeypatch.setattr(confirm, "claim_pending_action", AsyncMock(side_effect=[claimed, None]))
    apply_use = AsyncMock(return_value="✅ Recorded: 2 litre cutting_oil used. Remaining: 6 litre.")
    monkeypatch.setitem(confirm._APPLY_FNS, "use", apply_use)
    query = make_query("confirm:yes")
    update = make_update(query)
    context = make_context(WORKER)

    await confirm.confirm_callback(update, context)  # first tap
    await confirm.confirm_callback(update, context)  # second tap, same message

    apply_use.assert_awaited_once()
    query.edit_message_text.assert_awaited_once_with("✅ Recorded: 2 litre cutting_oil used. Remaining: 6 litre.")
    assert query.answer.call_args_list[-1].args == (confirm.EXPIRED_TEXT,)


async def test_confirm_yes_passes_the_tapped_message_id_to_claim(monkeypatch):
    claim = AsyncMock(return_value=None)
    monkeypatch.setattr(confirm, "claim_pending_action", claim)
    query = make_query("confirm:yes", message_id=999)
    update = make_update(query)
    context = make_context(WORKER)

    await confirm.confirm_callback(update, context)

    claim.assert_awaited_once_with(None, WORKER.telegram_id, prompt_message_id=999)


async def test_confirm_yes_apply_error_replies_generic_message_and_does_not_raise(monkeypatch):
    claimed = pending("use", {"item_id": 7, "qty": "2", "note": None})
    monkeypatch.setattr(confirm, "claim_pending_action", AsyncMock(return_value=claimed))
    apply_use = AsyncMock(side_effect=RuntimeError("connection reset"))
    monkeypatch.setitem(confirm._APPLY_FNS, "use", apply_use)
    query = make_query("confirm:yes")
    update = make_update(query)
    context = make_context(WORKER)

    await confirm.confirm_callback(update, context)  # must not raise

    query.edit_message_text.assert_awaited_once_with(confirm.DB_ERROR_TEXT)


async def test_confirm_dispatch_table_covers_every_action_type():
    expected = {"use", "restock", "request", "report", "additem", "setthreshold", "adduser", "count"}
    assert set(confirm._APPLY_FNS.keys()) == expected
    assert set(confirm._CANCELLED_TEXT_BY_ACTION.keys()) == expected


# ── confirm_callback: pick:<n> ───────────────────────────────────────────


async def test_pick_resolves_into_the_confirm_prompt_and_restages_in_place(monkeypatch):
    pick_row = pending(
        "pick_item",
        {"candidates": ["cutting_oil", "cutting_wax"], "resume_action_type": "use", "resume_payload": {"qty": "2", "note": None}},
    )
    monkeypatch.setattr(confirm, "get_pending_action", AsyncMock(return_value=pick_row))
    resolved_item = Item(id=7, code="cutting_oil", name="Cutting Oil", unit="litre", current_qty=8, reorder_threshold=10, is_active=True)
    monkeypatch.setattr(confirm, "resolve_item", AsyncMock(return_value=ItemMatch(item=resolved_item)))
    upsert = AsyncMock()
    monkeypatch.setattr(confirm, "upsert_pending_action", upsert)
    query = make_query("pick:0")
    update = make_update(query)
    context = make_context(WORKER)

    await confirm.confirm_callback(update, context)

    upsert.assert_awaited_once()
    kwargs = upsert.call_args.kwargs
    assert kwargs["action_type"] == "use"
    assert kwargs["payload"]["item_id"] == 7
    assert kwargs["payload"]["item_code"] == "cutting_oil"
    assert kwargs["prompt_message_id"] == 555
    query.edit_message_text.assert_awaited_once()
    (prompt_text,), edit_kwargs = query.edit_message_text.call_args
    assert "cutting_oil" in prompt_text
    assert edit_kwargs["reply_markup"] is not None


async def test_pick_with_mismatched_message_id_shows_item_gone(monkeypatch):
    pick_row = pending(
        "pick_item",
        {"candidates": ["cutting_oil"], "resume_action_type": "use", "resume_payload": {"qty": "2", "note": None}},
        prompt_message_id=1,
    )
    monkeypatch.setattr(confirm, "get_pending_action", AsyncMock(return_value=pick_row))
    query = make_query("pick:0", message_id=2)
    update = make_update(query)
    context = make_context(WORKER)

    await confirm.confirm_callback(update, context)

    query.edit_message_text.assert_awaited_once_with(confirm.ITEM_GONE_TEXT)


async def test_pick_with_deactivated_item_shows_item_gone(monkeypatch):
    pick_row = pending(
        "pick_item",
        {"candidates": ["cutting_oil"], "resume_action_type": "use", "resume_payload": {"qty": "2", "note": None}},
    )
    monkeypatch.setattr(confirm, "get_pending_action", AsyncMock(return_value=pick_row))
    monkeypatch.setattr(confirm, "resolve_item", AsyncMock(return_value=ItemMatch(item=None)))
    query = make_query("pick:0")
    update = make_update(query)
    context = make_context(WORKER)

    await confirm.confirm_callback(update, context)

    query.edit_message_text.assert_awaited_once_with(confirm.ITEM_GONE_TEXT)


async def test_pick_out_of_range_index_shows_item_gone(monkeypatch):
    pick_row = pending(
        "pick_item",
        {"candidates": ["cutting_oil"], "resume_action_type": "use", "resume_payload": {"qty": "2", "note": None}},
    )
    monkeypatch.setattr(confirm, "get_pending_action", AsyncMock(return_value=pick_row))
    query = make_query("pick:5")
    update = make_update(query)
    context = make_context(WORKER)

    await confirm.confirm_callback(update, context)

    query.edit_message_text.assert_awaited_once_with(confirm.ITEM_GONE_TEXT)


# ── confirmation_reply (plain-text Y/N fallback) ─────────────────────────


async def test_confirmation_ignores_non_yn_text(monkeypatch):
    get_pending = AsyncMock(side_effect=AssertionError("must not query pending actions"))
    monkeypatch.setattr(confirm, "get_pending_action", get_pending)
    message = SimpleNamespace(text="hello", reply_text=AsyncMock())
    update = SimpleNamespace(effective_message=message)
    context = make_context(WORKER)

    await confirm.confirmation_reply(update, context)

    message.reply_text.assert_not_called()


async def test_confirmation_ignores_unregistered_sender(monkeypatch):
    get_pending = AsyncMock(side_effect=AssertionError("must not query pending actions"))
    monkeypatch.setattr(confirm, "get_pending_action", get_pending)
    message = SimpleNamespace(text="Y", reply_text=AsyncMock())
    update = SimpleNamespace(effective_message=message)
    context = make_context(None)

    await confirm.confirmation_reply(update, context)

    message.reply_text.assert_not_called()


async def test_confirmation_yes_with_no_pending_row_is_ignored(monkeypatch):
    monkeypatch.setattr(confirm, "get_pending_action", AsyncMock(return_value=None))
    claim = AsyncMock(side_effect=AssertionError("nothing to claim"))
    monkeypatch.setattr(confirm, "claim_pending_action", claim)
    message = SimpleNamespace(text="Y", reply_text=AsyncMock())
    update = SimpleNamespace(effective_message=message)
    context = make_context(WORKER)

    await confirm.confirmation_reply(update, context)

    message.reply_text.assert_not_called()


async def test_confirmation_ignores_a_pending_pick_item_row():
    """A pick_item row has no Y/N meaning — it needs a candidate tap, not
    a text reply — so a bare "Y" must not consume or discard it."""
    pick_row = pending("pick_item", {"candidates": ["cutting_oil"], "resume_action_type": "use", "resume_payload": {}})

    async def get_pending(conn, telegram_id):
        return pick_row

    import stockping.handlers.confirm as confirm_module

    orig_get = confirm_module.get_pending_action
    orig_claim = confirm_module.claim_pending_action
    confirm_module.get_pending_action = get_pending
    confirm_module.claim_pending_action = AsyncMock(side_effect=AssertionError("must not claim a pick_item row"))
    try:
        message = SimpleNamespace(text="Y", reply_text=AsyncMock())
        update = SimpleNamespace(effective_message=message)
        context = make_context(WORKER)

        await confirm.confirmation_reply(update, context)
    finally:
        confirm_module.get_pending_action = orig_get
        confirm_module.claim_pending_action = orig_claim

    message.reply_text.assert_not_called()


async def test_confirmation_yes_dispatches_to_the_matching_apply_function_for_a_non_use_action(monkeypatch):
    """Regression test: the old /use-only confirmation_reply is gone —
    this must resolve any staged action type, not just use."""
    claimed = pending("restock", {"item_id": 7, "qty": "10", "note": None})
    monkeypatch.setattr(confirm, "get_pending_action", AsyncMock(return_value=claimed))
    monkeypatch.setattr(confirm, "claim_pending_action", AsyncMock(return_value=claimed))
    apply_restock = AsyncMock(return_value="✅ Recorded: 10 litre cutting_oil restocked. Now: 18 litre.")
    monkeypatch.setitem(confirm._APPLY_FNS, "restock", apply_restock)
    message = SimpleNamespace(text="y", reply_text=AsyncMock())
    update = SimpleNamespace(effective_message=message)
    context = make_context(WORKER)

    await confirm.confirmation_reply(update, context)

    apply_restock.assert_awaited_once_with(None, bot=context.bot, worker=WORKER, payload=claimed.payload)
    message.reply_text.assert_awaited_once_with("✅ Recorded: 10 litre cutting_oil restocked. Now: 18 litre.")


async def test_confirmation_no_discards_without_calling_apply(monkeypatch):
    claimed = pending("use", {"item_id": 7, "qty": "10", "note": None})
    monkeypatch.setattr(confirm, "get_pending_action", AsyncMock(return_value=claimed))
    monkeypatch.setattr(confirm, "claim_pending_action", AsyncMock(return_value=claimed))
    apply_use = AsyncMock(side_effect=AssertionError("must not apply on N"))
    monkeypatch.setitem(confirm._APPLY_FNS, "use", apply_use)
    message = SimpleNamespace(text="N", reply_text=AsyncMock())
    update = SimpleNamespace(effective_message=message)
    context = make_context(WORKER)

    await confirm.confirmation_reply(update, context)

    apply_use.assert_not_awaited()
    message.reply_text.assert_awaited_once_with(confirm._CANCELLED_TEXT_BY_ACTION["use"])
