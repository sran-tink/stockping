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

    Exactly one of `item` or `suggestion` is meaningful at a time:
    `item` set means resolution succeeded outright; `item` None with
    `suggestion` set means "not found, but did you mean this code?" (the
    caller still has to ask the worker to retype the command — bot-spec.md
    §5 never auto-substitutes a fuzzy match); both None means no plausible
    candidate at all.
    """

    item: Item | None
    suggestion: str | None = None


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
        normalized_query, candidates_by_normalized.keys(), n=1, cutoff=_FUZZY_CUTOFF
    )
    if close:
        return ItemMatch(item=None, suggestion=candidates_by_normalized[close[0]])

    return ItemMatch(item=None, suggestion=None)
