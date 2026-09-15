"""Tests for stockping.items — see CLAUDE.md's Testing section."""

from __future__ import annotations

import pytest

from stockping.items import resolve_item


async def _insert_item(conn, code="cutting_oil", name="Cutting Oil", unit="litre", is_active=True) -> int:
    async with conn.cursor() as cur:
        await cur.execute(
            "INSERT INTO items (code, name, unit, is_active) VALUES (%s, %s, %s, %s) RETURNING id",
            (code, name, unit, is_active),
        )
        row = await cur.fetchone()
    return row["id"]


async def test_exact_code_match(conn):
    await _insert_item(conn, "cutting_oil")

    match = await resolve_item(conn, "cutting_oil")

    assert match.item is not None
    assert match.item.code == "cutting_oil"
    assert match.suggestion is None


async def test_space_and_case_insensitive_match(conn):
    await _insert_item(conn, "cutting_oil")

    match = await resolve_item(conn, "Cutting Oil")

    assert match.item is not None
    assert match.item.code == "cutting_oil"


async def test_underscore_insensitive_match(conn):
    await _insert_item(conn, "cutting_oil")

    match = await resolve_item(conn, "CUTTING_OIL")

    assert match.item is not None
    assert match.item.code == "cutting_oil"


async def test_fuzzy_typo_suggests_single_close_candidate(conn):
    await _insert_item(conn, "cutting_oil")

    match = await resolve_item(conn, "cutting_oyl")

    assert match.item is None
    assert match.suggestion == "cutting_oil"


async def test_no_plausible_candidate_returns_no_suggestion(conn):
    await _insert_item(conn, "cutting_oil")

    match = await resolve_item(conn, "zzz_totally_unrelated")

    assert match.item is None
    assert match.suggestion is None


async def test_inactive_item_is_never_matched(conn):
    await _insert_item(conn, "retired_item", is_active=False)

    match = await resolve_item(conn, "retired_item")

    assert match.item is None
    assert match.suggestion is None


async def test_direct_current_qty_write_is_rejected_by_guard_trigger(conn):
    """Closes a gap from milestone 1: the guard trigger in schema.sql had
    never been exercised against a real Postgres. This proves it fires.
    """
    item_id = await _insert_item(conn)

    with pytest.raises(Exception, match="current_qty must not be written directly"):
        await conn.execute("UPDATE items SET current_qty = 999 WHERE id = %s", (item_id,))
