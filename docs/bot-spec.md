# StockPing — Telegram Bot Specification (Rev 3.0)

## 1. Interface Principles

- Commands use short item **codes** (`cutting_oil`), not display names; `/list` and fuzzy matching help discovery.
- Replies are **≤2 lines** where possible — workers are on a phone, mid-task.
- Every command confirms the resulting stock level so errors surface immediately.
- The bot distinguishes `worker` and `pic` roles from the `workers` table; PIC-only commands reject non-PIC senders.

## 2. Worker Commands

### `/start`
First contact. If the Telegram user is registered: greeting + role. If not: "You're not registered. Ask your PIC to add you. Your ID: `<telegram_id>`" (Registration is manual: PIC or admin inserts a row into `workers`.) The ID is included so onboarding doesn't require reading server logs — see `KIV.md` #3.

### `/help`
Full command reference, split by role.

### `/use <item> <qty> [note]`
```
Worker:   /use cutting_oil 2 line A
Reply:    ✅ Recorded: 2 litre cutting_oil used. Remaining: 8 litre.
```
Ledger row: type `use`, qty 2. If remaining stock falls to/below threshold, the *evaluator* (not this handler) alerts the PIC — up to 60 s later.

### `/restock <item> <qty> [note]`
```
Reply:    ✅ Recorded: 10 litre cutting_oil restocked. Now: 18 litre.
```
Type `restock`. Available to any active worker in v1 (trust model; revisit in v2).

### `/request <item> <qty> [note]`
```
Reply:    📨 Request sent to PIC: 3 pcs safety_glove.
PIC DM:   📨 Request from Ali: 3 pcs safety_glove. "for line B"
```
Type `request`. **Immediate** PIC DM — no evaluator, no cooldown. No stock effect.

### `/report <damaged|missing> <item> <qty> [note]`
```
Worker:   /report damaged vernier_caliper 1 dropped and bent
Reply:    🛠️ Recorded: 1 pcs vernier_caliper damaged. PIC notified.
PIC DM:   ⚠️ DAMAGED — vernier_caliper x1, reported by Ali: "dropped and bent"
```
Type `damage` or `missing`. Immediate PIC DM + escalation (see §4). Stock effect: −qty.

### `/list [search]`
```
Worker:   /list
Reply:    cutting_oil — 8 litre (LOW)
          safety_glove — 45 pcs

Worker:   /list oil
Reply:    cutting_oil — 8 litre (LOW)
          (or "❓ No items match 'oil'." if nothing matches; "No items yet." if the catalog is empty and there's no search term)
```
`search` matches case-insensitively against both `code` and `name`; omitted, it lists every active item. `(LOW)` marks `current_qty <= reorder_threshold`, same condition as `/low`. Max 10 items per message — a longer result ends with a "…and N more" hint instead of a second message or pagination buttons.

## 3. PIC Commands

Every command below rejects a non-PIC sender with the "PIC-only command" reply in §5, checked in the handler itself — `registration_gate` only verifies the sender is *some* registered worker, not that they're the PIC.

| Command | Behavior |
|---|---|
| `/low` | All items with `current_qty <= reorder_threshold`, with qty and threshold |
| `/stock <item>` | Current stock + last 5 transactions (who, what, when) |
| `/digest` | Today's totals: uses, restocks, requests, damage/missing, low-stock list, plus any damage/missing report that ran out its 3 escalations without being acknowledged (§4). Also pushed once a day at 07:00 `SITE_TZ` by the evaluator — see below |
| `/additem <code> <unit> <threshold> <name...>` | Create item with 0 stock. Display name comes last because it contains spaces ("Cutting Oil 20W") — with it in the middle, positional parsing can't tell where the name ends and the unit begins |
| `/setthreshold <item> <qty>` | Update reorder threshold |
| `/adduser <telegram_id> <name...> <role>` | Register a worker or PIC without touching SQL (`KIV.md`'s now-settled onboarding item). `role` is last (`worker`/`pic`) since `name` is the only field that can contain spaces — the reverse of `/additem`'s ordering, same reasoning. Rejects a second active PIC (the same `idx_workers_single_active_pic` constraint from §4) and a `telegram_id` that's already registered, active or not |
| `/count <item> <actual_qty>` | Correct stock to match a physical count (`KIV.md`'s now-settled adjustment item). The PIC reports what they counted, not a delta — asking for a difference is more error-prone. The bot computes `actual_qty - current_qty` and ledgers it as `adjustment_up` or `adjustment_down`, whichever applies, so `qty` stays always-positive (`data-model.md` §2). No ledger row if the count already matches |

```
PIC:      /low
Reply:    📉 Low stock (1):
          cutting_oil — 8 litre (threshold 10)
          (or "✅ No items at or below threshold." if none)

PIC:      /stock cutting_oil
Reply:    cutting_oil: 8 litre (threshold 10)
          Last 5:
          2026-09-15 10:00 Ali use -2
          2026-09-15 09:00 Ali restock +10 "delivery"

PIC:      /digest
Reply:    📊 Digest for 2026-09-15
          Uses: 3 (qty 7)
          Restocks: 1 (qty 10)
          Requests: 1 (qty 3)
          Damage: 1 (qty 1)
          Missing: 0 (qty 0)
          Adjustments (up): 0 (qty 0)
          Adjustments (down): 0 (qty 0)
          📉 Low stock (1): cutting_oil
          ⚠️ Unacknowledged after max escalations (1):
          - ⚠️ DAMAGED — vernier_caliper x1, reported by Ali

PIC:      /additem cutting_oil litre 10 Cutting Oil 20W
Reply:    ✅ Added cutting_oil — Cutting Oil 20W (litre), threshold 10.

PIC:      /setthreshold cutting_oil 5
Reply:    ✅ cutting_oil threshold set to 5 litre.

PIC:      /adduser 123456789 Ali Bin Ahmad worker
Reply:    ✅ Added Ali Bin Ahmad as worker (ID 123456789).

PIC:      /count cutting_oil 11
Reply:    ✅ Count recorded: cutting_oil was 8, now 11 litre (+3).
          (or "✅ cutting_oil already matches: 8 litre. No change made." if the count matches)
```

## 4. PIC Notifications

v1 assumes exactly **one active PIC** (`workers.role = 'pic' AND is_active`), enforced by a partial unique index (`schema.sql`'s `idx_workers_single_active_pic`) — a second concurrent active PIC is a constraint violation, not a silently-ambiguous state. Multiple PICs are out of scope for v1 (see `KIV.md`'s now-settled note).

Telegram **cannot DM a user who has never pressed /start** — the send fails with a `Forbidden` (403) error. If the configured PIC hasn't started the bot yet, every notification below silently fails at the Telegram API; the handler catches this, logs it loudly, and does not fail the worker's own command (the ledger write already succeeded). This must be a documented deployment step: the PIC presses /start before relying on alerts.

| Event | Trigger | Latency | Dedupe/Cooldown |
|---|---|---|---|
| Low stock | Evaluator, 60 s cycle | ≤2 min after crossing | One alert per low-stock *episode* (re-armed when stock recovers above threshold), plus a 4-hour re-alert while it stays low — see `data-model.md` → `item_alert_state` |
| Request | Bot handler, on `/request` | Immediate | One DM per request |
| Damage/Missing | Bot handler, on `/report` | Immediate | One DM per report |
| Escalation | Damage/missing unacknowledged 30 min | Repeat every 30 min until acknowledged | Max 3 repeats (tracked in `alert_events.escalation_count`/`last_notified_at`), then logged as "unacknowledged" in digest |

Low-stock message format:
```
📉 LOW STOCK — cutting_oil: 8 litre left (threshold 10)
```
Damage/missing format includes the reporter and note. PIC acknowledges by **replying directly to the alert DM** (Telegram's native reply-to) — any reply text counts, the bot doesn't parse it. The bot reads `message.reply_to_message.message_id`, matches it against `alert_events.telegram_message_id`, and sets `acknowledged_at` on that exact row, replying `✅ Acknowledged.`. A plain reply that isn't a reply-to a tracked alert message is ignored (falls through to the `/use` Y/N confirm path instead — see §7).

Escalation is checked on the same 60-second evaluator tick as low-stock — one scheduled job, not two. Each reminder resends the original alert text wrapped with a count, e.g. `🔁 Reminder (1/3) — ⚠️ DAMAGED — vernier_caliper x1, reported by Ali`, and only increments `escalation_count`/`last_notified_at` once the DM actually sends — a failed send (PIC hasn't `/start`ed) is retried the next tick instead of burning one of the 3 escalations on a DM that never arrived.

## 4a. Pending Confirmations (`/use` exceeding stock)

When `/use` would take `current_qty` negative, the bot doesn't ledger it immediately: it writes a `pending_confirmations` row keyed by the worker's `telegram_id` and asks "Reply Y to confirm." A bare `Y` (case-insensitive) from that sender looks up the row; if found and under ~2 minutes old, the bot inserts the original `use` transaction and deletes the row. Anything else — timeout, a new command, "N" — discards it. One pending row per sender; a second `/use` overwrites the first.

## 5. Error Replies

| Situation | Reply |
|---|---|
| Unknown sender | "You're not registered. Ask your PIC to add you. Your ID: `<telegram_id>`" |
| Unknown item code | "❓ No item 'cutting oyl'. Did you mean cutting_oil? Reply /use cutting_oil 2" |
| Non-numeric qty | "Qty must be a number: /use cutting_oil 2" |
| Zero/negative qty | "Qty must be greater than 0." |
| Use exceeds current stock | "⚠️ Only 8 left. Recorded anyway (8→−2)? Reply Y to confirm." — ledger records what workers say; inventory going negative is a signal, not a blocked operation |
| Missing arguments | The command's usage line, e.g. "Usage: /use <item> <qty> [note]" |
| PIC-only command from worker | "This command is for the PIC only." |
| DB error | "⚠️ Couldn't record that — please try again in a moment." (full error to logs, never to the user) |

## 6. Item Matching

Exact code match first. If no exact match: case-insensitive and underscore/space-insensitive match. If still nothing: simple similarity (edit distance or difflib) over active item codes; single candidate ≥ threshold confidence → suggest; multiple or low confidence → ask which. This applies to every command that takes an item.

## 7. Implementation Notes

- python-telegram-bot v20+: handlers are `async def`; DB calls go through async psycopg only, via the shared `psycopg_pool.AsyncConnectionPool` (see `CLAUDE.md` → Database). No `asyncio.to_thread()` wrapping sync psycopg — one DB-access style in the whole codebase.
- Exactly one process may call `getUpdates` — never run two bot instances on one token.
- Unknown-senders check happens in a single `TypeHandler`/filter before command handlers — one gate, not per-command.
- Plain-text (non-command) messages go through one handler with fixed precedence: (1) message is a reply to a tracked alert DM → acknowledgment path; (2) else sender has a `pending_confirmations` row under ~2 min old and the text is `Y`/`N` → confirmation path; (3) else ignore. A sender who is both PIC and worker can match (1) and (2) at once — precedence resolves it, and the two paths never both fire.
- All timestamps are TIMESTAMPTZ; the bot formats in a single configured timezone (site local).
- Every handler logs: telegram_id, command, resolved item, result. The ledger is the audit trail; logs are for debugging only.