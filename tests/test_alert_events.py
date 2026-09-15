"""Tests for stockping.alert_events — see CLAUDE.md's Testing section."""

from __future__ import annotations

from stockping.alert_events import insert_alert_event, set_alert_event_message_id


async def _insert_item(conn, code="cutting_oil") -> int:
    async with conn.cursor() as cur:
        await cur.execute(
            "INSERT INTO items (code, name, unit) VALUES (%s, %s, %s) RETURNING id",
            (code, "Cutting Oil", "litre"),
        )
        row = await cur.fetchone()
    return row["id"]


async def test_insert_alert_event_returns_the_new_row(conn):
    item_id = await _insert_item(conn)

    event = await insert_alert_event(
        conn, item_id=item_id, type="damage", idempotency_key="damage:1", message="⚠️ DAMAGED — x1"
    )

    assert event is not None
    assert event.item_id == item_id
    assert event.type == "damage"
    assert event.idempotency_key == "damage:1"
    assert event.message == "⚠️ DAMAGED — x1"
    assert event.acknowledged_at is None
    assert event.escalation_count == 0
    assert event.telegram_message_id is None
    assert event.last_notified_at is not None


async def test_insert_alert_event_returns_none_on_duplicate_idempotency_key(conn):
    item_id = await _insert_item(conn)
    first = await insert_alert_event(
        conn, item_id=item_id, type="request", idempotency_key="request:5", message="first"
    )
    assert first is not None

    second = await insert_alert_event(
        conn, item_id=item_id, type="request", idempotency_key="request:5", message="second"
    )

    assert second is None


async def test_set_alert_event_message_id_updates_the_row(conn):
    item_id = await _insert_item(conn)
    event = await insert_alert_event(
        conn, item_id=item_id, type="missing", idempotency_key="missing:9", message="⚠️ MISSING — x1"
    )

    await set_alert_event_message_id(conn, event.id, 555)

    async with conn.cursor() as cur:
        await cur.execute("SELECT telegram_message_id FROM alert_events WHERE id = %s", (event.id,))
        row = await cur.fetchone()
    assert row["telegram_message_id"] == 555
