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
_CANDIDATE_LIMIT = 5

# Most candidates offered by the guided-flow item picker (milestone 8,
# bot-spec.md §6a) — a natural-language search ("6mm end mill") can match
# many items; the worker taps one instead of retyping a code.
_SEARCH_LIMIT = 10


@dataclass(frozen=True)
class Item:
    id: int
    code: str
    name: str
    unit: str
    current_qty: Decimal
    # None means "no low-stock alert for this item" (schema.sql: nullable,
    # no default) — some items sit at 0 qty routinely and aren't restocked
    # on a schedule, so they shouldn't page anyone. Every SQL comparison
    # against this column (`current_qty <= reorder_threshold`) is already
    # NULL-safe and simply never matches for these items; Python-side
    # comparisons must guard for None explicitly instead.
    reorder_threshold: Decimal | None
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


async def get_item_by_id(conn: AsyncConnection, item_id: int) -> Item | None:
    """Re-fetch by id — used wherever a caller must re-validate a
    previously-shown item is still active before acting on it (a guided
    flow's picker taps and confirm step never trust cached qty/is_active)."""
    async with conn.cursor() as cur:
        await cur.execute(f"SELECT {_ITEM_COLUMNS} FROM items WHERE id = %s AND is_active", (item_id,))
        row = await cur.fetchone()
    return Item(**row) if row is not None else None


async def item_code_exists(conn: AsyncConnection, code: str) -> bool:
    """Checked before /additem inserts, regardless of is_active — codes stay
    unique across retired items too (items.code's UNIQUE constraint)."""
    async with conn.cursor() as cur:
        await cur.execute("SELECT 1 FROM items WHERE code = %s", (code,))
        return await cur.fetchone() is not None


async def insert_item(conn: AsyncConnection, *, code: str, name: str, unit: str, reorder_threshold: Decimal | None) -> Item:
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


async def update_item_threshold(conn: AsyncConnection, item_id: int, reorder_threshold: Decimal | None) -> Item | None:
    """/setthreshold. `reorder_threshold=None` turns off the low-stock alert
    for this item. Returns None if item_id doesn't exist (resolve_item
    should already have ruled that out for every real caller)."""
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


async def search_items(conn: AsyncConnection, query: str, limit: int = _SEARCH_LIMIT) -> list[Item]:
    """Natural-language item search for the guided flow (milestone 8,
    bot-spec.md §6a) — "6mm end mill", "M6 screw", "coolant" — as opposed to
    resolve_item's single-code resolution used by typed commands.

    Search order (required order, milestone 8 Feature 3):
      1. exact active item code
      2. case-insensitive partial code
      3. case-insensitive full name match
      4. case-insensitive partial name match
      5. alias field, when an item has any (owner-managed; never populated
         by application code — see the `aliases` column comment in schema.sql)
      6. token match across name words (multi-word queries like "6mm end mill"
         matching "End Mill 6mm 4 Flute" regardless of word order), then
      7. fuzzy suggestion-only fallback (difflib against code+name) if
         nothing above matched at all.

    Always returns candidates for the caller to present as buttons — never
    auto-selects, even when there's exactly one result (bot-spec.md §6a:
    the worker must tap before a guided workflow continues).
    """
    query = query.strip()
    if not query:
        return []

    async with conn.cursor() as cur:
        await cur.execute(
            f"""
            SELECT {_ITEM_COLUMNS} FROM (
                SELECT {_ITEM_COLUMNS},
                    CASE
                        WHEN code = %(query)s THEN 1
                        WHEN code ILIKE %(pattern)s THEN 2
                        WHEN name ILIKE %(query)s THEN 3
                        WHEN name ILIKE %(pattern)s THEN 4
                        WHEN EXISTS (SELECT 1 FROM unnest(aliases) AS a WHERE a ILIKE %(pattern)s) THEN 5
                        ELSE 9
                    END AS priority
                FROM items
                WHERE is_active
            ) matched
            WHERE priority < 9
            ORDER BY priority, code
            LIMIT %(limit)s
            """,
            {"query": query, "pattern": f"%{query}%", "limit": limit},
        )
        rows = await cur.fetchall()
    if rows:
        return [Item(**row) for row in rows]

    tokens = query.split()
    if len(tokens) > 1:
        conditions = " AND ".join(f"name ILIKE %(t{i})s" for i in range(len(tokens)))
        params = {f"t{i}": f"%{token}%" for i, token in enumerate(tokens)}
        params["limit"] = limit
        async with conn.cursor() as cur:
            await cur.execute(
                f"SELECT {_ITEM_COLUMNS} FROM items WHERE is_active AND ({conditions}) ORDER BY code LIMIT %(limit)s",
                params,
            )
            rows = await cur.fetchall()
        if rows:
            return [Item(**row) for row in rows]

    async with conn.cursor() as cur:
        await cur.execute(f"SELECT {_ITEM_COLUMNS} FROM items WHERE is_active")
        all_rows = await cur.fetchall()
    all_items = [Item(**row) for row in all_rows]

    by_key: dict[str, Item] = {}
    for item in all_items:
        by_key[_normalize(item.code)] = item
        by_key[_normalize(item.name)] = item

    close = difflib.get_close_matches(_normalize(query), by_key.keys(), n=limit, cutoff=_FUZZY_CUTOFF)
    seen_ids: set[int] = set()
    result: list[Item] = []
    for key in close:
        item = by_key[key]
        if item.id not in seen_ids:
            seen_ids.add(item.id)
            result.append(item)
    return result
