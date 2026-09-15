"""Tests for stockping.pending_confirmations — see CLAUDE.md's Testing section."""

from __future__ import annotations

from decimal import Decimal

from stockping.pending_confirmations import (
    delete_pending_confirmation,
    get_pending_confirmation,
    upsert_pending_confirmation,
)


async def _insert_item(conn, code="cutting_oil") -> int:
    async with conn.cursor() as cur:
        await cur.execute(
            "INSERT INTO items (code, name, unit) VALUES (%s, %s, %s) RETURNING id",
            (code, "Cutting Oil", "litre"),
        )
        row = await cur.fetchone()
    return row["id"]


async def test_missing_pending_confirmation_returns_none(conn):
    pending = await get_pending_confirmation(conn, 999999)
    assert pending is None


async def test_upsert_then_get_round_trips(conn):
    item_id = await _insert_item(conn)

    await upsert_pending_confirmation(conn, telegram_id=111, item_id=item_id, qty=Decimal("5"), note="urgent")
    pending = await get_pending_confirmation(conn, 111)

    assert pending is not None
    assert pending.item_id == item_id
    assert pending.qty == Decimal("5.00")
    assert pending.note == "urgent"


async def test_second_upsert_overwrites_the_first(conn):
    item_a = await _insert_item(conn, "item_a")
    item_b = await _insert_item(conn, "item_b")
    await upsert_pending_confirmation(conn, telegram_id=111, item_id=item_a, qty=Decimal("5"), note=None)

    await upsert_pending_confirmation(conn, telegram_id=111, item_id=item_b, qty=Decimal("9"), note="second")
    pending = await get_pending_confirmation(conn, 111)

    assert pending.item_id == item_b
    assert pending.qty == Decimal("9.00")
    assert pending.note == "second"


async def test_delete_removes_the_row(conn):
    item_id = await _insert_item(conn)
    await upsert_pending_confirmation(conn, telegram_id=111, item_id=item_id, qty=Decimal("5"), note=None)

    await delete_pending_confirmation(conn, 111)

    assert await get_pending_confirmation(conn, 111) is None


async def test_delete_of_nonexistent_row_is_a_noop(conn):
    await delete_pending_confirmation(conn, 999999)  # must not raise


async def test_expired_pending_confirmation_is_treated_as_absent(conn):
    item_id = await _insert_item(conn)
    async with conn.cursor() as cur:
        await cur.execute(
            """
            INSERT INTO pending_confirmations (telegram_id, item_id, qty, created_at)
            VALUES (%s, %s, %s, now() - interval '5 minutes')
            """,
            (111, item_id, Decimal("5")),
        )

    assert await get_pending_confirmation(conn, 111) is None
