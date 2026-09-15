"""Tests for stockping.workers — see CLAUDE.md's Testing section."""

from __future__ import annotations

import pytest

from stockping.workers import get_active_pic, get_worker_by_telegram_id, insert_worker, telegram_id_exists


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


async def test_get_active_pic_returns_none_when_no_pic_registered(conn):
    pic = await get_active_pic(conn)
    assert pic is None


async def test_get_active_pic_finds_the_registered_pic(conn):
    await conn.execute(
        "INSERT INTO workers (telegram_id, name, role) VALUES (%s, %s, %s)",
        (999, "Sam", "pic"),
    )
    pic = await get_active_pic(conn)
    assert pic is not None
    assert pic.name == "Sam"
    assert pic.role == "pic"


async def test_get_active_pic_ignores_deactivated_pic(conn):
    await conn.execute(
        "INSERT INTO workers (telegram_id, name, role, is_active) VALUES (%s, %s, %s, false)",
        (998, "Retired PIC", "pic"),
    )
    pic = await get_active_pic(conn)
    assert pic is None


async def test_second_active_pic_violates_unique_index(conn):
    await conn.execute(
        "INSERT INTO workers (telegram_id, name, role) VALUES (%s, %s, %s)",
        (1001, "Sam", "pic"),
    )
    with pytest.raises(Exception, match="idx_workers_single_active_pic"):
        await conn.execute(
            "INSERT INTO workers (telegram_id, name, role) VALUES (%s, %s, %s)",
            (1002, "Second PIC", "pic"),
        )


# ── telegram_id_exists ────────────────────────────────────────────────────


async def test_telegram_id_exists_true_for_a_registered_id(conn):
    await conn.execute(
        "INSERT INTO workers (telegram_id, name, role) VALUES (%s, %s, %s)", (2001, "Ali", "worker")
    )

    assert await telegram_id_exists(conn, 2001) is True


async def test_telegram_id_exists_true_even_when_deactivated(conn):
    await conn.execute(
        "INSERT INTO workers (telegram_id, name, role, is_active) VALUES (%s, %s, %s, false)",
        (2002, "Retired", "worker"),
    )

    assert await telegram_id_exists(conn, 2002) is True


async def test_telegram_id_exists_false_for_an_unknown_id(conn):
    assert await telegram_id_exists(conn, 999999999) is False


# ── insert_worker ─────────────────────────────────────────────────────────


async def test_insert_worker_creates_an_active_worker(conn):
    worker = await insert_worker(conn, telegram_id=3001, name="Ali", role="worker")

    assert worker.telegram_id == 3001
    assert worker.name == "Ali"
    assert worker.role == "worker"
    assert worker.is_active is True


async def test_insert_worker_rejects_a_duplicate_telegram_id(conn):
    await insert_worker(conn, telegram_id=3002, name="Ali", role="worker")

    with pytest.raises(Exception, match="duplicate key"):
        await insert_worker(conn, telegram_id=3002, name="Someone Else", role="worker")


async def test_insert_worker_rejects_a_second_active_pic(conn):
    await insert_worker(conn, telegram_id=3003, name="Sam", role="pic")

    with pytest.raises(Exception, match="idx_workers_single_active_pic"):
        await insert_worker(conn, telegram_id=3004, name="Second PIC", role="pic")
