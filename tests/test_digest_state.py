"""Tests for stockping.digest_state — see CLAUDE.md's Testing section."""

from __future__ import annotations

from datetime import date

from stockping.digest_state import get_last_digest_sent_on, set_last_digest_sent_on


async def test_last_digest_sent_on_starts_as_none(conn):
    assert await get_last_digest_sent_on(conn) is None


async def test_set_last_digest_sent_on_is_read_back(conn):
    await set_last_digest_sent_on(conn, date(2026, 9, 15))

    assert await get_last_digest_sent_on(conn) == date(2026, 9, 15)


async def test_set_last_digest_sent_on_overwrites_the_previous_value(conn):
    await set_last_digest_sent_on(conn, date(2026, 9, 14))
    await set_last_digest_sent_on(conn, date(2026, 9, 15))

    assert await get_last_digest_sent_on(conn) == date(2026, 9, 15)
