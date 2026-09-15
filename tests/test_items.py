"""Tests for stockping.items — see CLAUDE.md's Testing section."""

from __future__ import annotations

from decimal import Decimal

import pytest

from stockping.items import get_low_stock_items, insert_item, item_code_exists, list_items, resolve_item, update_item_threshold


async def _insert_item(
    conn,
    code="cutting_oil",
    name="Cutting Oil",
    unit="litre",
    is_active=True,
    current_qty=Decimal("0"),
    reorder_threshold=Decimal("0"),
) -> int:
    async with conn.cursor() as cur:
        await cur.execute(
            """
            INSERT INTO items (code, name, unit, is_active, current_qty, reorder_threshold)
            VALUES (%s, %s, %s, %s, %s, %s) RETURNING id
            """,
            (code, name, unit, is_active, current_qty, reorder_threshold),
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
    assert match.candidates == ()


async def test_ambiguous_query_returns_multiple_candidates_instead_of_a_suggestion(conn):
    await _insert_item(conn, "cutting_oil")
    await _insert_item(conn, "cutting_wax")

    match = await resolve_item(conn, "cutting_o")

    assert match.item is None
    assert match.suggestion is None
    assert set(match.candidates) == {"cutting_oil", "cutting_wax"}


async def test_ambiguous_query_caps_candidates_at_the_limit(conn):
    for code in ("cutting_oil", "cutting_wax", "cutting_gel", "cutting_paste"):
        await _insert_item(conn, code)

    match = await resolve_item(conn, "cutting_")

    assert match.item is None
    assert len(match.candidates) <= 3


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


# ── get_low_stock_items ───────────────────────────────────────────────────


async def test_get_low_stock_items_returns_items_at_or_below_threshold(conn):
    await _insert_item(conn, code="cutting_oil", current_qty=Decimal("8"), reorder_threshold=Decimal("10"))
    await _insert_item(conn, code="safety_glove", current_qty=Decimal("45"), reorder_threshold=Decimal("10"))

    items = await get_low_stock_items(conn)

    assert [i.code for i in items] == ["cutting_oil"]


async def test_get_low_stock_items_excludes_inactive_items(conn):
    await _insert_item(conn, code="retired_item", current_qty=Decimal("1"), reorder_threshold=Decimal("10"), is_active=False)

    items = await get_low_stock_items(conn)

    assert items == []


async def test_get_low_stock_items_returns_empty_when_nothing_is_low(conn):
    await _insert_item(conn, code="safety_glove", current_qty=Decimal("45"), reorder_threshold=Decimal("10"))

    items = await get_low_stock_items(conn)

    assert items == []


# ── item_code_exists ──────────────────────────────────────────────────────


async def test_item_code_exists_true_for_an_existing_code(conn):
    await _insert_item(conn, code="cutting_oil")

    assert await item_code_exists(conn, "cutting_oil") is True


async def test_item_code_exists_true_even_for_an_inactive_item(conn):
    await _insert_item(conn, code="retired_item", is_active=False)

    assert await item_code_exists(conn, "retired_item") is True


async def test_item_code_exists_false_for_an_unknown_code(conn):
    assert await item_code_exists(conn, "nonexistent") is False


# ── insert_item ───────────────────────────────────────────────────────────


async def test_insert_item_creates_a_zero_stock_item(conn):
    item = await insert_item(conn, code="cutting_oil", name="Cutting Oil", unit="litre", reorder_threshold=Decimal("10"))

    assert item.code == "cutting_oil"
    assert item.current_qty == Decimal("0.00")
    assert item.reorder_threshold == Decimal("10.00")
    assert item.is_active is True


async def test_insert_item_rejects_a_duplicate_code(conn):
    await insert_item(conn, code="cutting_oil", name="A", unit="litre", reorder_threshold=Decimal("0"))

    with pytest.raises(Exception, match="items_code_key|duplicate key"):
        await insert_item(conn, code="cutting_oil", name="B", unit="litre", reorder_threshold=Decimal("0"))


# ── update_item_threshold ─────────────────────────────────────────────────


async def test_update_item_threshold_changes_the_threshold(conn):
    item_id = await _insert_item(conn, reorder_threshold=Decimal("10"))

    updated = await update_item_threshold(conn, item_id, Decimal("5"))

    assert updated.reorder_threshold == Decimal("5.00")


async def test_update_item_threshold_returns_none_for_an_unknown_item(conn):
    updated = await update_item_threshold(conn, 999999, Decimal("5"))

    assert updated is None


# ── list_items ────────────────────────────────────────────────────────────


async def test_list_items_with_no_search_returns_all_active_items_sorted_by_code(conn):
    await _insert_item(conn, code="safety_glove")
    await _insert_item(conn, code="cutting_oil")

    items = await list_items(conn)

    assert [i.code for i in items] == ["cutting_oil", "safety_glove"]


async def test_list_items_excludes_inactive_items(conn):
    await _insert_item(conn, code="cutting_oil")
    await _insert_item(conn, code="retired_item", is_active=False)

    items = await list_items(conn)

    assert [i.code for i in items] == ["cutting_oil"]


async def test_list_items_search_matches_code_case_insensitively(conn):
    await _insert_item(conn, code="cutting_oil", name="Cutting Oil")
    await _insert_item(conn, code="safety_glove", name="Safety Glove")

    items = await list_items(conn, "CUTTING")

    assert [i.code for i in items] == ["cutting_oil"]


async def test_list_items_search_matches_name(conn):
    await _insert_item(conn, code="cutting_oil", name="Cutting Oil 20W")

    items = await list_items(conn, "20w")

    assert [i.code for i in items] == ["cutting_oil"]


async def test_list_items_search_with_no_matches_returns_empty(conn):
    await _insert_item(conn, code="cutting_oil")

    items = await list_items(conn, "zzz_no_match")

    assert items == []
