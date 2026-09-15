"""Queries against the `items` table, plus the shared item resolver.

One repo module per table — see CLAUDE.md's Project Layout section.

`resolve_item` is the "one shared resolver used by every command that
takes an item" called for in CLAUDE.md's Gotchas and specified in
docs/bot-spec.md §6: exact code match, then case/underscore-insensitive
match, then a fuzzy suggestion. Every handler that takes an item code
(/use, /restock, and later /request, /report, /stock, /setthreshold)
should call this instead of writing its own lookup.
"""

from __future__ import annotations

import difflib
from dataclasses import dataclass
from decimal import Decimal

from psycopg import AsyncConnection

_ITEM_COLUMNS = "id, code, name, unit, current_qty, reorder_threshold, is_active"

# Below this difflib ratio a fuzzy match is considered noise rather than a
# plausible typo — bot-spec.md §6's "low confidence" case, treated the same
# as no match at all.
_FUZZY_CUTOFF = 0.6

# Most candidates offered when the query is ambiguous between several
# plausible codes — bot-spec.md §6's "multiple ... ask which" case.
_CANDIDATE_LIMIT = 3


@dataclass(frozen=True)
class Item:
    id: int
    code: str
    name: str
    unit: str
    current_qty: Decimal
    reorder_threshold: Decimal
    is_active: bool


@dataclass(frozen=True)
class ItemMatch:
    """Result of resolve_item.

    `item` set means resolution succeeded outright. `item` None with
    `suggestion` set means "not found, but did you mean this single code?"
    (a typed-command caller still has to ask the worker to retype — bot-spec.md
    §5 never auto-substitutes a fuzzy match). `item` None with `candidates`
    holding 2+ codes means the query is ambiguous between several
    plausible matches — bot-spec.md §6's "ask which" case; a DB-affecting
    handler stages an inline-button picker for this instead of a text
    reply (handlers/keyboards.py's stage_item_picker). All three empty
    means no plausible candidate at all. `suggestion` and `candidates` are
    never both non-empty: exactly one plausible match sets `suggestion`,
    two or more set `candidates` instead.
    """

    item: Item | None
    suggestion: str | None = None
    candidates: tuple[str, ...] = ()


async def get_low_stock_items(conn: AsyncConnection) -> list[Item]:
    """Active items at or below their reorder threshold — bot-spec.md §3's
    `/low`. Unlike the evaluator's claim query, this never mutates
    anything: it's a plain read for a PIC to check any time."""
    async with conn.cursor() as cur:
        await cur.execute(
            f"SELECT {_ITEM_COLUMNS} FROM items WHERE is_active AND current_qty <= reorder_threshold ORDER BY code"
        )
        rows = await cur.fetchall()
    return [Item(**row) for row in rows]


async def list_items(conn: AsyncConnection, search: str | None = None) -> list[Item]:
    """Active items, optionally filtered by a case-insensitive substring
    match on code or name — bot-spec.md §2's `/list [search]` (FR-5).

    Unlike resolve_item, this is a browse/search: it can return any number
    of matches (including zero or many), not a single resolved item.
    """
    async with conn.cursor() as cur:
        if search:
            pattern = f"%{search}%"
            await cur.execute(
                f"SELECT {_ITEM_COLUMNS} FROM items WHERE is_active AND (code ILIKE %s OR name ILIKE %s) ORDER BY code",
                (pattern, pattern),
            )
        else:
            await cur.execute(f"SELECT {_ITEM_COLUMNS} FROM items WHERE is_active ORDER BY code")
        rows = await cur.fetchall()
    return [Item(**row) for row in rows]


async def item_code_exists(conn: AsyncConnection, code: str) -> bool:
    """Checked before /additem inserts, regardless of is_active — codes stay
    unique across retired items too (items.code's UNIQUE constraint)."""
    async with conn.cursor() as cur:
        await cur.execute("SELECT 1 FROM items WHERE code = %s", (code,))
        return await cur.fetchone() is not None


async def insert_item(conn: AsyncConnection, *, code: str, name: str, unit: str, reorder_threshold: Decimal) -> Item:
    """/additem — bot-spec.md §3: created with 0 stock (the column default)."""
    async with conn.cursor() as cur:
        await cur.execute(
            f"""
            INSERT INTO items (code, name, unit, reorder_threshold)
            VALUES (%s, %s, %s, %s)
            RETURNING {_ITEM_COLUMNS}
            """,
            (code, name, unit, reorder_threshold),
        )
        row = await cur.fetchone()
    return Item(**row)


async def update_item_threshold(conn: AsyncConnection, item_id: int, reorder_threshold: Decimal) -> Item | None:
    """/setthreshold. None if item_id doesn't exist (resolve_item should
    already have ruled that out for every real caller)."""
    async with conn.cursor() as cur:
        await cur.execute(
            f"UPDATE items SET reorder_threshold = %s WHERE id = %s RETURNING {_ITEM_COLUMNS}",
            (reorder_threshold, item_id),
        )
        row = await cur.fetchone()
    return Item(**row) if row is not None else None


def _normalize(code: str) -> str:
    """Case/underscore/space-insensitive form used for the second match pass."""
    return code.strip().lower().replace(" ", "_")


async def resolve_item(conn: AsyncConnection, query: str) -> ItemMatch:
    async with conn.cursor() as cur:
        await cur.execute(
            f"SELECT {_ITEM_COLUMNS} FROM items WHERE code = %s AND is_active",
            (query,),
        )
        row = await cur.fetchone()
        if row is not None:
            return ItemMatch(item=Item(**row))

        await cur.execute(f"SELECT {_ITEM_COLUMNS} FROM items WHERE is_active")
        rows = await cur.fetchall()

    normalized_query = _normalize(query)
    for row in rows:
        if _normalize(row["code"]) == normalized_query:
            return ItemMatch(item=Item(**row))

    candidates_by_normalized = {_normalize(row["code"]): row["code"] for row in rows}
    close = difflib.get_close_matches(
        normalized_query, candidates_by_normalized.keys(), n=_CANDIDATE_LIMIT, cutoff=_FUZZY_CUTOFF
    )
    if len(close) == 1:
        return ItemMatch(item=None, suggestion=candidates_by_normalized[close[0]])
    if len(close) >= 2:
        return ItemMatch(item=None, candidates=tuple(candidates_by_normalized[c] for c in close))

    return ItemMatch(item=None, suggestion=None)
