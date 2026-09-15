"""Tests for stockping.item_alert_state — see CLAUDE.md's Testing section.

These exercise the real claim/re-arm queries from data-model.md §2 against
Postgres, since their correctness under concurrent evaluator ticks is the
entire point of doing them as single atomic UPDATEs.
"""

from __future__ import annotations

from decimal import Decimal

from stockping.item_alert_state import claim_low_stock_alerts, ensure_alert_state_rows, rearm_recovered_items


async def _insert_item(conn, code="cutting_oil", current_qty=Decimal("8"), reorder_threshold=Decimal("10"), is_active=True) -> int:
    async with conn.cursor() as cur:
        await cur.execute(
            """
            INSERT INTO items (code, name, unit, current_qty, reorder_threshold, is_active)
            VALUES (%s, %s, %s, %s, %s, %s) RETURNING id
            """,
            (code, code.title(), "litre", current_qty, reorder_threshold, is_active),
        )
        row = await cur.fetchone()
    return row["id"]


async def _insert_alert_state(conn, item_id: int, *, is_armed: bool, last_sent_at_sql: str | None = None) -> None:
    if last_sent_at_sql is None:
        await conn.execute(
            "INSERT INTO item_alert_state (item_id, alert_type, is_armed) VALUES (%s, 'low_stock', %s)",
            (item_id, is_armed),
        )
    else:
        await conn.execute(
            f"""
            INSERT INTO item_alert_state (item_id, alert_type, is_armed, last_sent_at)
            VALUES (%s, 'low_stock', %s, {last_sent_at_sql})
            """,
            (item_id, is_armed),
        )


async def _get_alert_state(conn, item_id: int):
    async with conn.cursor() as cur:
        await cur.execute(
            "SELECT is_armed, last_sent_at FROM item_alert_state WHERE item_id = %s AND alert_type = 'low_stock'",
            (item_id,),
        )
        return await cur.fetchone()


# ── ensure_alert_state_rows ──────────────────────────────────────────────


async def test_ensure_alert_state_rows_creates_a_row_for_each_active_item(conn):
    active_id = await _insert_item(conn, code="cutting_oil")
    inactive_id = await _insert_item(conn, code="retired_item", is_active=False)

    await ensure_alert_state_rows(conn)

    assert (await _get_alert_state(conn, active_id))["is_armed"] is True
    assert await _get_alert_state(conn, inactive_id) is None


async def test_ensure_alert_state_rows_does_not_reset_an_existing_row(conn):
    item_id = await _insert_item(conn)
    await _insert_alert_state(conn, item_id, is_armed=False)

    await ensure_alert_state_rows(conn)

    assert (await _get_alert_state(conn, item_id))["is_armed"] is False


# ── rearm_recovered_items ────────────────────────────────────────────────


async def test_rearm_recovered_items_arms_an_item_back_above_threshold(conn):
    item_id = await _insert_item(conn, current_qty=Decimal("20"), reorder_threshold=Decimal("10"))
    await _insert_alert_state(conn, item_id, is_armed=False)

    await rearm_recovered_items(conn)

    assert (await _get_alert_state(conn, item_id))["is_armed"] is True


async def test_rearm_recovered_items_leaves_a_still_low_item_unarmed(conn):
    item_id = await _insert_item(conn, current_qty=Decimal("5"), reorder_threshold=Decimal("10"))
    await _insert_alert_state(conn, item_id, is_armed=False)

    await rearm_recovered_items(conn)

    assert (await _get_alert_state(conn, item_id))["is_armed"] is False


async def test_rearm_recovered_items_does_not_touch_an_already_armed_item(conn):
    item_id = await _insert_item(conn, current_qty=Decimal("20"), reorder_threshold=Decimal("10"))
    await _insert_alert_state(conn, item_id, is_armed=True)

    await rearm_recovered_items(conn)  # must not raise or misbehave on already-armed rows

    assert (await _get_alert_state(conn, item_id))["is_armed"] is True


# ── claim_low_stock_alerts ───────────────────────────────────────────────


async def test_claim_low_stock_alerts_claims_an_armed_item_at_threshold(conn):
    item_id = await _insert_item(conn, code="cutting_oil", current_qty=Decimal("8"), reorder_threshold=Decimal("10"))
    await _insert_alert_state(conn, item_id, is_armed=True)

    claims = await claim_low_stock_alerts(conn)

    assert len(claims) == 1
    claim = claims[0]
    assert claim.item_id == item_id
    assert claim.code == "cutting_oil"
    assert claim.unit == "litre"
    assert claim.current_qty == Decimal("8.00")
    assert claim.reorder_threshold == Decimal("10.00")
    assert claim.last_sent_at is not None

    state = await _get_alert_state(conn, item_id)
    assert state["is_armed"] is False
    assert state["last_sent_at"] is not None


async def test_claim_low_stock_alerts_skips_an_item_above_threshold(conn):
    item_id = await _insert_item(conn, current_qty=Decimal("20"), reorder_threshold=Decimal("10"))
    await _insert_alert_state(conn, item_id, is_armed=True)

    claims = await claim_low_stock_alerts(conn)

    assert claims == []


async def test_claim_low_stock_alerts_skips_an_unarmed_item_within_cooldown(conn):
    item_id = await _insert_item(conn, current_qty=Decimal("8"), reorder_threshold=Decimal("10"))
    await _insert_alert_state(conn, item_id, is_armed=False, last_sent_at_sql="now()")

    claims = await claim_low_stock_alerts(conn)

    assert claims == []


async def test_claim_low_stock_alerts_reclaims_after_the_4_hour_cooldown(conn):
    item_id = await _insert_item(conn, current_qty=Decimal("8"), reorder_threshold=Decimal("10"))
    await _insert_alert_state(conn, item_id, is_armed=False, last_sent_at_sql="now() - interval '5 hours'")

    claims = await claim_low_stock_alerts(conn)

    assert len(claims) == 1
    assert claims[0].item_id == item_id


async def test_claim_low_stock_alerts_skips_an_inactive_item(conn):
    item_id = await _insert_item(conn, current_qty=Decimal("8"), reorder_threshold=Decimal("10"), is_active=False)
    await _insert_alert_state(conn, item_id, is_armed=True)

    claims = await claim_low_stock_alerts(conn)

    assert claims == []


async def test_claim_low_stock_alerts_is_atomic_and_never_double_claims(conn):
    """Two calls back-to-back must not both claim the same episode — the
    whole point of doing this as a single UPDATE ... RETURNING."""
    item_id = await _insert_item(conn, current_qty=Decimal("8"), reorder_threshold=Decimal("10"))
    await _insert_alert_state(conn, item_id, is_armed=True)

    first = await claim_low_stock_alerts(conn)
    second = await claim_low_stock_alerts(conn)

    assert len(first) == 1
    assert second == []
