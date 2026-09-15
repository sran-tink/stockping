"""Tests for stockping.pending_actions — see CLAUDE.md's Testing section."""

from __future__ import annotations

from stockping.pending_actions import (
    claim_pending_action,
    get_pending_action,
    upsert_pending_action,
)


async def test_missing_pending_action_returns_none(conn):
    pending = await get_pending_action(conn, 999999)
    assert pending is None


async def test_upsert_then_get_round_trips(conn):
    await upsert_pending_action(
        conn, telegram_id=111, action_type="use",
        payload={"item_id": 7, "qty": "5", "note": "urgent"}, prompt="Use 5 litre?",
    )
    pending = await get_pending_action(conn, 111)

    assert pending is not None
    assert pending.action_type == "use"
    assert pending.payload == {"item_id": 7, "qty": "5", "note": "urgent"}
    assert pending.prompt == "Use 5 litre?"
    assert pending.prompt_message_id is None


async def test_upsert_with_message_id_round_trips(conn):
    await upsert_pending_action(
        conn, telegram_id=111, action_type="restock",
        payload={"item_id": 7, "qty": "10"}, prompt="Restock 10?", prompt_message_id=555,
    )
    pending = await get_pending_action(conn, 111)

    assert pending.prompt_message_id == 555


async def test_second_upsert_overwrites_the_first(conn):
    await upsert_pending_action(
        conn, telegram_id=111, action_type="use", payload={"item_id": 1, "qty": "5"}, prompt="a"
    )

    await upsert_pending_action(
        conn, telegram_id=111, action_type="restock", payload={"item_id": 2, "qty": "9"}, prompt="b"
    )
    pending = await get_pending_action(conn, 111)

    assert pending.action_type == "restock"
    assert pending.payload == {"item_id": 2, "qty": "9"}
    assert pending.prompt == "b"


async def test_expired_pending_action_is_treated_as_absent(conn):
    async with conn.cursor() as cur:
        await cur.execute(
            """
            INSERT INTO pending_actions (telegram_id, action_type, payload, prompt, created_at)
            VALUES (%s, %s, %s, %s, now() - interval '5 minutes')
            """,
            (111, "use", '{"item_id": 1, "qty": "5"}', "a"),
        )

    assert await get_pending_action(conn, 111) is None


# ── claim_pending_action ──────────────────────────────────────────────────


async def test_claim_returns_none_when_nothing_pending(conn):
    assert await claim_pending_action(conn, 999999) is None


async def test_claim_removes_and_returns_the_row(conn):
    await upsert_pending_action(conn, telegram_id=111, action_type="use", payload={"item_id": 1, "qty": "5"}, prompt="a")

    claimed = await claim_pending_action(conn, 111)

    assert claimed is not None
    assert claimed.action_type == "use"
    assert await get_pending_action(conn, 111) is None


async def test_second_claim_on_the_same_row_returns_none(conn):
    """Regression test for the double-tap/redelivered-callback hazard:
    claim_pending_action must be a single atomic DELETE ... RETURNING, so a
    second claim (e.g. a retried callback) can never see the same row
    twice and double-apply it."""
    await upsert_pending_action(conn, telegram_id=111, action_type="use", payload={"item_id": 1, "qty": "5"}, prompt="a")

    first = await claim_pending_action(conn, 111)
    second = await claim_pending_action(conn, 111)

    assert first is not None
    assert second is None


async def test_claim_with_matching_prompt_message_id_succeeds(conn):
    await upsert_pending_action(
        conn, telegram_id=111, action_type="use", payload={"item_id": 1, "qty": "5"}, prompt="a", prompt_message_id=555
    )

    claimed = await claim_pending_action(conn, 111, prompt_message_id=555)

    assert claimed is not None


async def test_claim_with_mismatched_prompt_message_id_returns_none(conn):
    """Regression test for the stale-button hazard: a button rendered on
    an older message must not resolve a newer pending action staged under
    a different message id."""
    await upsert_pending_action(
        conn, telegram_id=111, action_type="use", payload={"item_id": 1, "qty": "5"}, prompt="a", prompt_message_id=555
    )

    claimed = await claim_pending_action(conn, 111, prompt_message_id=999)

    assert claimed is None
    # The row must still be there — a mismatched tap doesn't consume it.
    assert await get_pending_action(conn, 111) is not None


async def test_claim_of_expired_row_returns_none(conn):
    async with conn.cursor() as cur:
        await cur.execute(
            """
            INSERT INTO pending_actions (telegram_id, action_type, payload, prompt, created_at)
            VALUES (%s, %s, %s, %s, now() - interval '5 minutes')
            """,
            (111, "use", '{"item_id": 1, "qty": "5"}', "a"),
        )

    assert await claim_pending_action(conn, 111) is None
