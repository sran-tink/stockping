# StockPing — KIV (open decisions)

Design questions deliberately deferred. Each has enough context to pick up cold. Decide before starting the milestone it blocks; the specs in `docs/` are silent or inconsistent on these until then.

Settled items are not listed here — they've been folded into `docs/` and `CLAUDE.md` already.

No open items currently.

BUGS and features to consider:

- how to delete items (soft-delete by changing is_active status to false). Implement the telegram command in later milestones.

- the /report should allow users to report items which are not already in the list as this is a pilot run and the users are only reporting for 20 critical items in the shop
(misc report items/)
{{**Feature:** Let workers report damage/missing/report on items that exist in the shop but aren't worth adding to the tracked `items` catalog (non-critical, slow-moving, pilot-scope items) — without polluting inventory search/data with throwaway items.

**Why not just extend `/report`'s existing path:** `transactions.item_id` is a `NOT NULL` foreign key, and `transactions` is a hard append-only ledger everything else (stock levels, alerts, `/stock` history) is built on. A report with no real item can't flow through that table without weakening a core guarantee.

**Recommended approach — separate lightweight table (lower-risk option):**
- New table, e.g. `misc_reports` (worker_id, description text, note, type damaged/missing, created_at) — fully decoupled from `items`/`transactions`, so the ledger's append-only guarantee and existing stock/alert logic are untouched.
- `/report`'s flow (both typed and guided) needs a new branch: when item search comes up empty, instead of just "not found," offer "Report anyway as unlisted."
- Reuses the existing Yes/No confirm button plumbing (`pending_actions` / `stage_and_send_confirm`) but needs its own apply function, since unlisted reports have no `item_id` and don't touch stock.
- `_notify_pic` needs a variant that works without an item_id for the PIC notification text.

**Alternative considered and deprioritized:** making `transactions.item_id` nullable with a free-text description column — rejected as riskier, since every place that joins `transactions` to `items` (stock history, digest totals, evaluator) would need to handle the null case, and it blurs the ledger's meaning.

**Size estimate:** medium — one new table + module (per the project's "one module per table" convention), branching logic in both `/report` paths, a new apply/notify path reusing existing confirm plumbing, and new tests. Comparable in scope to a smaller past milestone (like `/list [search]`) — self-contained, doesn't touch the ledger, stock calculation, or alerts at all.}}