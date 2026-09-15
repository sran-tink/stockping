# StockPing — KIV (open decisions)

Design questions deliberately deferred. Each has enough context to pick up cold. Decide before starting the milestone it blocks; the specs in `docs/` are silent or inconsistent on these until then.

Settled items are not listed here — they've been folded into `docs/` and `CLAUDE.md` already.

---

## 1. `adjustment` can only increase stock

**Blocks:** milestone 2 (ledger), and any real stocktake.

`qty` is always positive and `adjustment` adds (`data-model.md` §2), so there is no way to correct stock *downward*. Real physical counts usually find less than the system claims — shrinkage, unlogged usage. `data-model.md` waves at "implied negative via re-count" but no mechanism exists.

Two knock-on problems:
- The PRD's own success criterion — "stock shown by the system matches a physical count (verified with the `adjustment` transaction type)" — is unachievable as specced.
- **No command anywhere creates an `adjustment` row.** PIC commands are `/low`, `/stock`, `/digest`, `/additem`, `/setthreshold` (`bot-spec.md` §3). The type exists in the data model but is unreachable from the bot.

Working around it by logging a fake `missing` would fire a damage/missing PIC alert and pollute the audit trail — not viable.

**Options**
- **(a) Split the type** into `adjustment_up` / `adjustment_down`, keeping the "qty always positive" invariant intact.
- (b) Allow signed `qty` for `adjustment` only — breaks the clean invariant everywhere else. Not recommended.
- **(c) Add `/count <item> <actual_qty>`** as a PIC command: the PIC types what they physically counted, the bot computes the delta and writes the correct type. Less error-prone than asking for a difference.

**Recommendation:** (a) + (c) together. Cheap to build — it's a transaction insert with a computed delta — and it closes the PRD's own success criterion.

---

## 2. Multiple PICs are undefined, and Telegram won't DM a PIC who hasn't started the bot

**Blocks:** milestone 3 (first PIC notifications).

**Two separate problems in one area.**

**Multiple PICs.** `workers.role` is `worker` or `pic`, and the specs say "DM the PIC" throughout — singular, never defined. If two rows have `role='pic'`: who receives the DM? Does either one acknowledging stop the escalation? Reply-threaded acks make this concrete — each PIC's DM gets a *different* `telegram_message_id`, so one `alert_events` row can't track both. You'd need one row per recipient, or a separate `alert_deliveries` table.

*Recommendation:* v1 assumes exactly one active PIC, enforced with a partial unique index (`CREATE UNIQUE INDEX ON workers ((role)) WHERE role = 'pic' AND is_active`). Revisit when a second PIC actually exists.

**The /start constraint.** A Telegram bot **cannot initiate a DM to a user who has never pressed /start** — the send fails with HTTP 403 "bot can't initiate conversation with a user". So the PIC must start the bot before any alert can reach them, or every notification silently fails. This is a deployment blocker if it's discovered late.

*Recommendation:* document it as a deployment step, handle the 403 explicitly (log it loudly, don't let it kill the evaluator tick), and consider a startup check that warns if the configured PIC has no recorded chat.

---

## 3. No way to onboard a worker without SQL (partially resolved)

**Blocks:** nothing technically, but it's the first thing that will hurt in real use.

Registration is a manual `INSERT` into `workers` (`bot-spec.md` §2). But `telegram_id` is Telegram's internal numeric user ID — **not** a phone number, and not derivable from one. No Bot API method looks up a user by phone. So the PIC has no way to discover a new worker's ID short of reading server logs, and can't pre-register anyone.

**Options**
- ~~(a) Minimum fix, one line: include the sender's own ID in the not-registered reply.~~ **Done** — applied in milestone 1 (`handlers/basic.py`, `bot-spec.md` §2/§5). Onboarding is now "message the bot, screenshot it to the PIC."
- **(b) Add `/adduser <telegram_id> <name> <role>`** as a PIC command, so onboarding never needs psql. Still open — needs a PIC-only command, which doesn't exist until milestone 5.

**Recommendation:** (b) once PIC commands exist (milestone 5) — worth revisiting then rather than before.

---

## 4. `/digest` is pull-only but described as a daily summary

**Blocks:** milestone 5.

`bot-spec.md` §3 lists `/digest` as a PIC-invoked command. But FR-9 calls it a "daily summary," and the escalation fallback ("max 3 repeats, then logged as *unacknowledged in digest*") implies something the PIC reliably sees. As specced, they have to remember to type it — so an unacknowledged damage report can end up surfacing nowhere.

**Options**
- (a) Keep it pull-only and rename to `/today`, and find another home for the unacknowledged-escalation endpoint.
- (b) Also push it on a schedule (e.g. 07:00 `SITE_TZ`). Note this adds a second scheduled job, which cuts against the "one scheduled job total" decision in `architecture.md` §3 — though it could ride the same evaluator tick with a "has today's digest been sent?" check.

**Recommendation:** (b) via the existing evaluator tick, so the PIC gets the day's summary without remembering. Either way, make `prd.md`, `bot-spec.md` and `architecture.md` agree — right now they don't.
