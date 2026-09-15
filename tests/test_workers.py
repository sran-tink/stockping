"""Tests for stockping.workers — see CLAUDE.md's Testing section."""

from __future__ import annotations

from stockping.workers import get_worker_by_telegram_id


async def test_unknown_telegram_id_returns_none(conn):
    worker = await get_worker_by_telegram_id(conn, 999999999)
    assert worker is None


async def test_registered_active_worker_is_found(conn):
    await conn.execute(
        "INSERT INTO workers (telegram_id, name, role) VALUES (%s, %s, %s)",
        (12345, "Ali", "worker"),
    )
    worker = await get_worker_by_telegram_id(conn, 12345)
    assert worker is not None
    assert worker.name == "Ali"
    assert worker.role == "worker"
    assert worker.is_active is True


async def test_deactivated_worker_is_treated_as_unregistered(conn):
    await conn.execute(
        "INSERT INTO workers (telegram_id, name, role, is_active) VALUES (%s, %s, %s, false)",
        (54321, "Retired", "worker"),
    )
    worker = await get_worker_by_telegram_id(conn, 54321)
    assert worker is None
