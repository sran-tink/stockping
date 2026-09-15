# StockPing — KIV (open decisions)

Design questions deliberately deferred. Each has enough context to pick up cold. Decide before starting the milestone it blocks; the specs in `docs/` are silent or inconsistent on these until then.

Settled items are not listed here — they've been folded into `docs/` and `CLAUDE.md` already.

---

## 1. `adjustment` can only increase stock

**Blocks:** any real stocktake.

`qty` is always positive and `adjustment` adds (`data-model.md` §2), so there is no way to correct stock *downward*. Real physical counts usually find less than the system claims — shrinkage, unlogged usage. `data-model.md` waves at "implied negative via re-count" but no mechanism exists.

Two knock-on problems:
- The PRD's own success criterion — "stock shown by the system matches a physical count (verified with the `adjustment` transaction type)" — is unachievable as specced.
- **No command creates an `adjustment` row.** Milestone 5's PIC commands (`/low`, `/stock`, `/digest`, `/additem`, `/setthreshold`, `/adduser`) don't include one either. The type exists in the data model but is still unreachable from the bot.

Working around it by logging a fake `missing` would fire a damage/missing PIC alert and pollute the audit trail — not viable.

**Options**
- **(a) Split the type** into `adjustment_up` / `adjustment_down`, keeping the "qty always positive" invariant intact.
- (b) Allow signed `qty` for `adjustment` only — breaks the clean invariant everywhere else. Not recommended.
- **(c) Add `/count <item> <actual_qty>`** as a PIC command: the PIC types what they physically counted, the bot computes the delta and writes the correct type. Less error-prone than asking for a difference.

**Recommendation:** (a) + (c) together. Cheap to build — it's a transaction insert with a computed delta — and it closes the PRD's own success criterion.
