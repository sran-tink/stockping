"""Shared pure parsing/formatting helpers for commands shaped like
`<item> <qty> [note]` — /use, /restock, /request, and /report all take
this shape (bot-spec.md §2). Kept dependency-free (no Update/Context, no
DB) so they're testable in isolation, matching handlers/ledger.py's split
between build_*/parse_* helpers and the async handlers that wire them up.
"""

from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal, InvalidOperation

from stockping.items import Item

QTY_NOT_POSITIVE_TEXT = "Qty must be greater than 0."
DB_ERROR_TEXT = "⚠️ Couldn't record that — please try again in a moment."
PIC_ONLY_TEXT = "This command is for the PIC only."


def parse_item_qty_note(args: Sequence[str]) -> tuple[str, str, str | None] | None:
    """Split `<item> <qty> [note...]` args. None if item or qty is missing."""
    if len(args) < 2:
        return None
    item_query, qty_text, *rest = args
    note = " ".join(rest) if rest else None
    return item_query, qty_text, note


def parse_qty(text: str) -> Decimal | None:
    """A positive-or-not Decimal, or None if `text` isn't a plain finite number.

    Decimal("nan")/Decimal("inf") parse without raising, so finiteness is
    checked explicitly — those aren't valid quantities either.
    """
    try:
        value = Decimal(text)
    except InvalidOperation:
        return None
    return value if value.is_finite() else None


def format_qty(value: Decimal) -> str:
    """Whole numbers print bare ('8'), fractional ones keep their digits ('8.5')."""
    integral = value.to_integral_value()
    if value == integral:
        return str(integral)
    return str(value.normalize())


def build_qty_not_numeric_reply(command: str) -> str:
    return f"Qty must be a number: /{command} <item> <qty> [note]"


def build_item_not_found_reply(query: str, suggestion: str | None, command: str, qty_text: str | None = None) -> str:
    """qty_text is optional so commands with no qty argument (/stock) can
    reuse this — the retry hint then omits the trailing qty."""
    if suggestion:
        retry_args = f"{suggestion} {qty_text}" if qty_text is not None else suggestion
        return f"❓ No item '{query}'. Did you mean {suggestion}? Reply /{command} {retry_args}"
    return f"❓ No item '{query}'."


def item_label(item: Item, qty: Decimal) -> str:
    """`3 pcs safety_glove` — the "<qty> <unit> <code>" phrase used in
    request/report messages to both the worker and the PIC."""
    return f"{format_qty(qty)} {item.unit} {item.code}"
