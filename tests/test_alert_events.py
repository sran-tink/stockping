"""Tests for stockping.alert_events — see CLAUDE.md's Testing section."""

from __future__ import annotations

from stockping.alert_events import (
    acknowledge_alert_event,
    get_events_due_for_escalation,
    get_unacknowledged_after_max_escalations,
    insert_alert_event,
    record_escalation,
    set_alert_event_message_id,
)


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


async def _age_last_notified(conn, alert_event_id: int, sql_interval: str) -> None:
    await conn.execute(
        f"UPDATE alert_events SET last_notified_at = now() - interval '{sql_interval}' WHERE id = %s",
        (alert_event_id,),
    )


# ── get_events_due_for_escalation ─────────────────────────────────────────


async def test_get_events_due_for_escalation_finds_a_stale_unacknowledged_report(conn):
    item_id = await _insert_item(conn)
    event = await insert_alert_event(conn, item_id=item_id, type="damage", idempotency_key="damage:1", message="m")
    await _age_last_notified(conn, event.id, "35 minutes")

    due = await get_events_due_for_escalation(conn)

    assert [e.id for e in due] == [event.id]


async def test_get_events_due_for_escalation_excludes_recently_notified(conn):
    item_id = await _insert_item(conn)
    event = await insert_alert_event(conn, item_id=item_id, type="damage", idempotency_key="damage:2", message="m")

    due = await get_events_due_for_escalation(conn)

    assert event.id not in [e.id for e in due]


async def test_get_events_due_for_escalation_excludes_acknowledged(conn):
    item_id = await _insert_item(conn)
    event = await insert_alert_event(conn, item_id=item_id, type="missing", idempotency_key="missing:1", message="m")
    await _age_last_notified(conn, event.id, "35 minutes")
    await conn.execute("UPDATE alert_events SET acknowledged_at = now() WHERE id = %s", (event.id,))

    due = await get_events_due_for_escalation(conn)

    assert event.id not in [e.id for e in due]


async def test_get_events_due_for_escalation_excludes_events_at_the_max(conn):
    item_id = await _insert_item(conn)
    event = await insert_alert_event(conn, item_id=item_id, type="damage", idempotency_key="damage:3", message="m")
    await _age_last_notified(conn, event.id, "35 minutes")
    await conn.execute("UPDATE alert_events SET escalation_count = 3 WHERE id = %s", (event.id,))

    due = await get_events_due_for_escalation(conn)

    assert event.id not in [e.id for e in due]


async def test_get_events_due_for_escalation_excludes_requests(conn):
    item_id = await _insert_item(conn)
    event = await insert_alert_event(conn, item_id=item_id, type="request", idempotency_key="request:1", message="m")
    await _age_last_notified(conn, event.id, "35 minutes")

    due = await get_events_due_for_escalation(conn)

    assert event.id not in [e.id for e in due]


# ── record_escalation ──────────────────────────────────────────────────────


async def test_record_escalation_increments_count_and_stores_the_new_message_id(conn):
    item_id = await _insert_item(conn)
    event = await insert_alert_event(conn, item_id=item_id, type="damage", idempotency_key="damage:4", message="m")

    await record_escalation(conn, event.id, 999)

    async with conn.cursor() as cur:
        await cur.execute(
            "SELECT escalation_count, telegram_message_id, last_notified_at FROM alert_events WHERE id = %s",
            (event.id,),
        )
        row = await cur.fetchone()
    assert row["escalation_count"] == 1
    assert row["telegram_message_id"] == 999
    assert row["last_notified_at"] > event.last_notified_at


# ── acknowledge_alert_event ────────────────────────────────────────────────


async def test_acknowledge_alert_event_sets_acknowledged_at(conn):
    item_id = await _insert_item(conn)
    event = await insert_alert_event(conn, item_id=item_id, type="damage", idempotency_key="damage:5", message="m")

    acked = await acknowledge_alert_event(conn, event.id)

    assert acked is not None
    assert acked.id == event.id
    assert acked.acknowledged_at is not None


async def test_acknowledge_alert_event_returns_none_for_an_unknown_id(conn):
    acked = await acknowledge_alert_event(conn, 424242)

    assert acked is None


async def test_acknowledge_alert_event_returns_none_when_already_acknowledged(conn):
    item_id = await _insert_item(conn)
    event = await insert_alert_event(conn, item_id=item_id, type="damage", idempotency_key="damage:6", message="m")
    first = await acknowledge_alert_event(conn, event.id)
    assert first is not None

    second = await acknowledge_alert_event(conn, event.id)

    assert second is None


async def test_acknowledge_still_works_after_an_escalation_replaced_the_message_id(conn):
    """Regression test for audit C1: record_escalation overwrites
    telegram_message_id with the reminder's id. Acknowledgment used to match
    on that column, so acknowledging from the *original* alert silently
    failed once a reminder had gone out. Keyed on the alert id, it can't."""
    item_id = await _insert_item(conn)
    event = await insert_alert_event(conn, item_id=item_id, type="damage", idempotency_key="damage:9", message="m")
    await set_alert_event_message_id(conn, event.id, 100)  # original DM
    await record_escalation(conn, event.id, 200)  # reminder 1 replaces it

    acked = await acknowledge_alert_event(conn, event.id)

    assert acked is not None
    assert acked.acknowledged_at is not None
    assert await get_events_due_for_escalation(conn) == []


# ── get_unacknowledged_after_max_escalations ───────────────────────────────


async def test_get_unacknowledged_after_max_escalations_finds_a_maxed_out_event(conn):
    item_id = await _insert_item(conn)
    event = await insert_alert_event(conn, item_id=item_id, type="damage", idempotency_key="damage:7", message="m")
    await conn.execute("UPDATE alert_events SET escalation_count = 3 WHERE id = %s", (event.id,))

    maxed = await get_unacknowledged_after_max_escalations(conn)

    assert [e.id for e in maxed] == [event.id]


async def test_get_unacknowledged_after_max_escalations_excludes_events_below_the_cap(conn):
    item_id = await _insert_item(conn)
    event = await insert_alert_event(conn, item_id=item_id, type="damage", idempotency_key="damage:8", message="m")
    await conn.execute("UPDATE alert_events SET escalation_count = 2 WHERE id = %s", (event.id,))

    maxed = await get_unacknowledged_after_max_escalations(conn)

    assert event.id not in [e.id for e in maxed]


async def test_get_unacknowledged_after_max_escalations_excludes_acknowledged_events(conn):
    item_id = await _insert_item(conn)
    event = await insert_alert_event(conn, item_id=item_id, type="missing", idempotency_key="missing:2", message="m")
    await conn.execute(
        "UPDATE alert_events SET escalation_count = 3, acknowledged_at = now() WHERE id = %s", (event.id,)
    )

    maxed = await get_unacknowledged_after_max_escalations(conn)

    assert event.id not in [e.id for e in maxed]


async def test_get_unacknowledged_after_max_escalations_excludes_requests(conn):
    item_id = await _insert_item(conn)
    event = await insert_alert_event(conn, item_id=item_id, type="request", idempotency_key="request:2", message="m")
    await conn.execute("UPDATE alert_events SET escalation_count = 3 WHERE id = %s", (event.id,))

    maxed = await get_unacknowledged_after_max_escalations(conn)

    assert event.id not in [e.id for e in maxed]
