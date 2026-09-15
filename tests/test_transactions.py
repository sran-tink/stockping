"""Tests for stockping.transactions — see CLAUDE.md's Testing section.

These exercise the real `apply_stock_delta` trigger against Postgres, not
a mock of it — the point is to prove current_qty derivation actually
works, per data-model.md §3.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal

from stockping.transactions import get_recent_transactions_for_item, get_totals_since, insert_transaction


async def _insert_worker(conn, telegram_id=111, name="Ali", role="worker") -> int:
    async with conn.cursor() as cur:
        await cur.execute(
            "INSERT INTO workers (telegram_id, name, role) VALUES (%s, %s, %s) RETURNING id",
            (telegram_id, name, role),
        )
        row = await cur.fetchone()
    return row["id"]


async def _insert_item(conn, code="cutting_oil", unit="litre") -> int:
    async with conn.cursor() as cur:
        await cur.execute(
            "INSERT INTO items (code, name, unit) VALUES (%s, %s, %s) RETURNING id",
            (code, "Cutting Oil", unit),
        )
        row = await cur.fetchone()
    return row["id"]


async def test_restock_increases_current_qty(conn):
    worker_id = await _insert_worker(conn)
    item_id = await _insert_item(conn)

    result = await insert_transaction(conn, item_id=item_id, worker_id=worker_id, type="restock", qty=Decimal("10"), note=None)

    assert result.item.current_qty == Decimal("10.00")


async def test_use_decreases_current_qty(conn):
    worker_id = await _insert_worker(conn)
    item_id = await _insert_item(conn)
    await insert_transaction(conn, item_id=item_id, worker_id=worker_id, type="restock", qty=Decimal("10"), note=None)

    result = await insert_transaction(conn, item_id=item_id, worker_id=worker_id, type="use", qty=Decimal("3"), note="line A")

    assert result.item.current_qty == Decimal("7.00")


async def test_use_can_take_stock_negative(conn):
    """Hard constraint: negative current_qty is a signal, never a blocked operation."""
    worker_id = await _insert_worker(conn)
    item_id = await _insert_item(conn)

    result = await insert_transaction(conn, item_id=item_id, worker_id=worker_id, type="use", qty=Decimal("5"), note=None)

    assert result.item.current_qty == Decimal("-5.00")


async def test_damage_decreases_current_qty(conn):
    worker_id = await _insert_worker(conn)
    item_id = await _insert_item(conn)
    await insert_transaction(conn, item_id=item_id, worker_id=worker_id, type="restock", qty=Decimal("10"), note=None)

    result = await insert_transaction(conn, item_id=item_id, worker_id=worker_id, type="damage", qty=Decimal("1"), note="dropped")

    assert result.item.current_qty == Decimal("9.00")


async def test_missing_decreases_current_qty(conn):
    worker_id = await _insert_worker(conn)
    item_id = await _insert_item(conn)
    await insert_transaction(conn, item_id=item_id, worker_id=worker_id, type="restock", qty=Decimal("10"), note=None)

    result = await insert_transaction(conn, item_id=item_id, worker_id=worker_id, type="missing", qty=Decimal("2"), note=None)

    assert result.item.current_qty == Decimal("8.00")


async def test_adjustment_up_increases_current_qty(conn):
    worker_id = await _insert_worker(conn)
    item_id = await _insert_item(conn)

    result = await insert_transaction(conn, item_id=item_id, worker_id=worker_id, type="adjustment_up", qty=Decimal("5"), note="recount")

    assert result.item.current_qty == Decimal("5.00")


async def test_adjustment_down_decreases_current_qty(conn):
    worker_id = await _insert_worker(conn)
    item_id = await _insert_item(conn)
    await insert_transaction(conn, item_id=item_id, worker_id=worker_id, type="restock", qty=Decimal("10"), note=None)

    result = await insert_transaction(conn, item_id=item_id, worker_id=worker_id, type="adjustment_down", qty=Decimal("3"), note="recount")

    assert result.item.current_qty == Decimal("7.00")


async def test_request_has_no_stock_effect(conn):
    worker_id = await _insert_worker(conn)
    item_id = await _insert_item(conn)
    await insert_transaction(conn, item_id=item_id, worker_id=worker_id, type="restock", qty=Decimal("10"), note=None)

    result = await insert_transaction(conn, item_id=item_id, worker_id=worker_id, type="request", qty=Decimal("3"), note=None)

    assert result.item.current_qty == Decimal("10.00")


async def test_ledger_row_is_recorded_with_type_qty_and_note(conn):
    worker_id = await _insert_worker(conn)
    item_id = await _insert_item(conn)

    await insert_transaction(conn, item_id=item_id, worker_id=worker_id, type="restock", qty=Decimal("10"), note="initial stock")

    async with conn.cursor() as cur:
        await cur.execute("SELECT type, qty, note, worker_id FROM transactions WHERE item_id = %s", (item_id,))
        row = await cur.fetchone()

    assert row["type"] == "restock"
    assert row["qty"] == Decimal("10.00")
    assert row["note"] == "initial stock"
    assert row["worker_id"] == worker_id


async def test_insert_transaction_returns_the_new_row_id(conn):
    worker_id = await _insert_worker(conn)
    item_id = await _insert_item(conn)

    result = await insert_transaction(conn, item_id=item_id, worker_id=worker_id, type="restock", qty=Decimal("10"), note=None)

    async with conn.cursor() as cur:
        await cur.execute("SELECT id FROM transactions WHERE item_id = %s", (item_id,))
        row = await cur.fetchone()
    assert result.transaction_id == row["id"]


async def test_current_qty_matches_recomputation_from_the_ledger(conn):
    """The reference formula from data-model.md §3, asserted directly."""
    worker_id = await _insert_worker(conn)
    item_id = await _insert_item(conn)
    await insert_transaction(conn, item_id=item_id, worker_id=worker_id, type="restock", qty=Decimal("20"), note=None)
    await insert_transaction(conn, item_id=item_id, worker_id=worker_id, type="use", qty=Decimal("5"), note=None)
    await insert_transaction(conn, item_id=item_id, worker_id=worker_id, type="damage", qty=Decimal("2"), note=None)
    await insert_transaction(conn, item_id=item_id, worker_id=worker_id, type="adjustment_up", qty=Decimal("3"), note=None)
    result = await insert_transaction(conn, item_id=item_id, worker_id=worker_id, type="adjustment_down", qty=Decimal("1"), note=None)

    async with conn.cursor() as cur:
        await cur.execute(
            """
            SELECT COALESCE(SUM(CASE
                WHEN type IN ('restock', 'adjustment_up') THEN qty
                WHEN type IN ('use', 'damage', 'missing', 'adjustment_down') THEN -qty
                ELSE 0
            END), 0) AS total
            FROM transactions WHERE item_id = %s
            """,
            (item_id,),
        )
        row = await cur.fetchone()

    assert result.item.current_qty == row["total"]


# ── get_recent_transactions_for_item ──────────────────────────────────────


async def test_get_recent_transactions_for_item_returns_newest_first_with_worker_name(conn):
    worker_id = await _insert_worker(conn, name="Ali")
    item_id = await _insert_item(conn)
    await insert_transaction(conn, item_id=item_id, worker_id=worker_id, type="restock", qty=Decimal("10"), note="delivery")
    await insert_transaction(conn, item_id=item_id, worker_id=worker_id, type="use", qty=Decimal("2"), note=None)

    entries = await get_recent_transactions_for_item(conn, item_id)

    assert [e.type for e in entries] == ["use", "restock"]
    assert entries[0].worker_name == "Ali"
    assert entries[0].qty == Decimal("2.00")
    assert entries[1].note == "delivery"


async def test_get_recent_transactions_for_item_respects_the_limit(conn):
    worker_id = await _insert_worker(conn)
    item_id = await _insert_item(conn)
    for _ in range(7):
        await insert_transaction(conn, item_id=item_id, worker_id=worker_id, type="restock", qty=Decimal("1"), note=None)

    entries = await get_recent_transactions_for_item(conn, item_id, limit=5)

    assert len(entries) == 5


async def test_get_recent_transactions_for_item_returns_empty_for_no_history(conn):
    item_id = await _insert_item(conn)

    entries = await get_recent_transactions_for_item(conn, item_id)

    assert entries == []


# ── get_totals_since ───────────────────────────────────────────────────────


async def test_get_totals_since_groups_by_type_within_the_window(conn):
    worker_id = await _insert_worker(conn)
    item_id = await _insert_item(conn)
    await insert_transaction(conn, item_id=item_id, worker_id=worker_id, type="use", qty=Decimal("2"), note=None)
    await insert_transaction(conn, item_id=item_id, worker_id=worker_id, type="use", qty=Decimal("3"), note=None)
    await insert_transaction(conn, item_id=item_id, worker_id=worker_id, type="restock", qty=Decimal("10"), note=None)

    start = datetime.now(timezone.utc) - timedelta(days=1)
    end = datetime.now(timezone.utc) + timedelta(days=1)
    totals = await get_totals_since(conn, start, end)

    by_type = {t.type: t for t in totals}
    assert by_type["use"].count == 2
    assert by_type["use"].qty_sum == Decimal("5.00")
    assert by_type["restock"].count == 1
    assert by_type["restock"].qty_sum == Decimal("10.00")


async def test_get_totals_since_excludes_transactions_outside_the_window(conn):
    worker_id = await _insert_worker(conn)
    item_id = await _insert_item(conn)
    await insert_transaction(conn, item_id=item_id, worker_id=worker_id, type="use", qty=Decimal("2"), note=None)

    start = datetime.now(timezone.utc) + timedelta(days=1)
    end = datetime.now(timezone.utc) + timedelta(days=2)
    totals = await get_totals_since(conn, start, end)

    assert totals == []
