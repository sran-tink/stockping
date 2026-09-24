# StockPing — KIV (open decisions)

Design questions deliberately deferred. Each has enough context to pick up cold. Decide before starting the milestone it blocks; the specs in `docs/` are silent or inconsistent on these until then.

Settled items are not listed here — they've been folded into `docs/` and `CLAUDE.md` already.

No open items currently.

BUGS and features to consider:

- how to delete items (soft-delete by changing is_active status to false). Implement the telegram command in later milestones.

- **Unlisted-item reports** — design plan below, ready to build (next milestone after milestone 9).

---

## Planned: reporting damaged/missing items that aren't in the catalog

### Problem

The pilot tracks only ~20 critical items, but workers see damaged or missing things all over the shop. Today `/report` can only reference an existing, active `items` row: typed `/report` replies "❓ No item 'x'", and the guided search offers only Search Again / Cancel. So the PIC never hears about most incidents. The workaround, `/additem` for every one-off thing, pollutes `/list`, search results and stock data with throwaway items.

### Constraints (from CLAUDE.md, not negotiable)

- `transactions` is the append-only stock ledger, and `transactions.item_id` is `NOT NULL`. An incident with no item must **not** go through it.
- Every DB-affecting action goes through the Yes/No confirm (`stage_and_send_confirm` → `handlers/confirm.py`). Guided flows never write directly.
- One repo module per table. Schema changes go into `schema.sql` **and** are applied as a hand-written, non-destructive `ALTER` on the live DB (no migration tool; see `docs/progress.md` on past drift).

### Design

**1. New table `misc_reports`**, the record of the incident. It's append-only, like the ledger, but separate from it.

```sql
CREATE TABLE misc_reports (
    id          SERIAL PRIMARY KEY,
    worker_id   INTEGER NOT NULL REFERENCES workers (id),
    type        TEXT NOT NULL CHECK (type IN ('damage', 'missing')),
    description TEXT NOT NULL CHECK (length(btrim(description)) BETWEEN 1 AND 200),
    note        TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
```

There's no qty column: an unlisted report is an incident, not a stock movement. Anything countable goes in the description ("2x 10mm spanner"). New repo module: `src/stockping/misc_reports.py` (`insert_misc_report`, `count_misc_reports_between` for the digest).

**2. Reuse `alert_events` for the PIC notification.** Don't build a second alert system.

```sql
ALTER TABLE alert_events
    ALTER COLUMN item_id DROP NOT NULL,
    ADD COLUMN misc_report_id INTEGER REFERENCES misc_reports (id),
    ADD CONSTRAINT alert_events_one_subject
        CHECK ((item_id IS NULL) <> (misc_report_id IS NULL));
```

- `type` stays `'damage'` / `'missing'`, so `get_events_due_for_escalation`, `get_unacknowledged_after_max_escalations`, the ✅ Acknowledge button (`ack:<alert_event_id>`) and the digest's "unacknowledged after max escalations" list all work **with zero changes**. Checked: nothing in `src/` joins `alert_events` to `items`; escalation, digest and ack only use `id`, `type` and `message`.
- Idempotency key: `misc_damage:<misc_report_id>` / `misc_missing:<misc_report_id>`. It's keyed on the report row, never on a date (CLAUDE.md hard constraint).
- The CHECK keeps every existing row valid (they all have `item_id`), and it enforces that every alert is about exactly one thing.
- Code touch points: `AlertEvent.item_id: int | None`; `insert_alert_event(conn, *, item_id=None, misc_report_id=None, …)`.

**3. Two entry points, both in the guided `/report` flow.** Both are needed.

- **No results:** the no-results message gets a third button, **📝 Report "<query>" as unlisted**.
- **Results that don't include it:** the pick list for the `report` flow gets a last row, **📝 Not in this list — report as unlisted**. Fuzzy search often returns *unrelated* items, and without this button a worker would be stuck choosing a wrong item or cancelling. (This is the most likely way the feature fails if it's left out.)
- The worker's **search text becomes the description**, so they don't type it twice. It's stored in the `guided` row's payload (`payload["last_query"]`, saved at the search step), **not** in `callback_data`, which Telegram caps at 64 bytes.
- The flow then jumps to the existing **note** step (type details, or Skip). There's no item-pick step and no qty step.
- Typed `/report damaged <unknown> …`: the not-found reply adds the hint *"Not in the list? Send /report with no arguments and tap 📝 Report as unlisted."* Don't add free-text parsing to the typed command.

**4. Confirm and write through the existing single write path.**

- New `pending_actions.action_type = 'misc_report'`, which needs adding to the `schema.sql` CHECK (plus a live `ALTER`). Payload: `{type, description, note}`.
- Prompt: *"Report "<description>" (not in the item list) as damaged? The PIC will be notified."*
- New `apply_misc_report` in `handlers/reports.py`, registered in `confirm._APPLY_FNS` and `_CANCELLED_TEXT_BY_ACTION`. It inserts the `misc_reports` row, then `insert_alert_event(misc_report_id=…)` → DM with the Acknowledge button → `set_alert_event_message_id`, the same sequence as `_notify_pic`. Generalise `_notify_pic` to take the alert subject, rather than copying it.
- PIC DM: `⚠️ DAMAGED (unlisted) — "broken bench vise", reported by Ali: "jaw cracked"`.

**5. Digest.** Add one line, `Unlisted reports: N`, counted from `misc_reports` for the site-local day. Unacknowledged unlisted reports already appear through the existing maxed-escalations list.

### Alternatives considered and rejected

- **Make `transactions.item_id` nullable:** breaks the ledger's meaning. Every `transactions` ⋈ `items` join (stock history, digest totals, trigger) would need a null case.
- **A hidden placeholder item (`UNLISTED`) with normal `damage` transactions:** the least code, but it's a hack. The placeholder's `current_qty` goes steadily negative, the qty is meaningless, the digest's Damage totals mix real stock losses with incidents, and the description ends up in `note`.
- **Notify the PIC once, with no `alert_events` row:** simpler, but unlisted incidents would get no Acknowledge button, no reminders and no digest entry. They'd get *weaker* follow-up than listed ones, when they're the reports most likely to be forgotten.
- **A separate `misc_alert_events` table:** duplicates escalation, ack and digest logic for no benefit over the nullable-subject CHECK.

### Out of scope (revisit after the pilot)

- Turning an unlisted report into a real catalog item. If the same description keeps recurring, the PIC runs `/additem`.
- A PIC command to list or search unlisted reports (the digest count plus the DMs are enough for the pilot).
- Photos. Out of scope in `prd.md` §5.

### Tests to write

- Repo (real Postgres): insert/count `misc_reports`. The description CHECK rejects blank and >200 chars. `alert_events` accepts exactly one of `item_id`/`misc_report_id` and rejects both or neither. The escalation query returns unacknowledged unlisted alerts.
- Guided: both escape buttons stage `misc_report` with the search text as the description. The pick-list button appears only for the `report` flow. A stale no-results/pick message is rejected (the `prompt_message_id` check, as for C3).
- Apply: writes `misc_reports` + `alert_events` with the `misc_<type>:<id>` key, the DM carries `ack:<id>`, and nothing is written to `transactions`. No PIC / DM failure still records the report.
- Confirm: `'misc_report'` is in the dispatch table (extend `test_confirm_dispatch_table_covers_every_action_type`).
- Digest: the unlisted count line.

### Size

Medium: one table + repo module, one `ALTER` on `alert_events`, one `pending_actions` CHECK change, two guided branches, one apply function, a small `_notify_pic` generalisation, a digest line, and ~20 tests. No changes to the ledger, stock trigger, low-stock evaluator or acknowledgement code.

### Deploy note

Apply to the live DB in one transaction, in this order: `CREATE TABLE misc_reports` → `ALTER TABLE alert_events …` → replace the `pending_actions` action_type CHECK. Take row counts before and after, as in past catch-ups (`docs/progress.md`). Update `docs/bot-spec.md` (§2 `/report`, §4 notifications, §6a guided flow) and `docs/data-model.md` in the same change.
