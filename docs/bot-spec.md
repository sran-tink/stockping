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
| `/additem <code> <unit> <threshold\|none> <name...>` | Create item with 0 stock. Display name comes last because it contains spaces ("Cutting Oil 20W") — with it in the middle, positional parsing can't tell where the name ends and the unit begins. `threshold` accepts `none` (or `off`/`-`/`n/a`) for items that routinely sit at 0 qty and shouldn't trigger a low-stock alert at all |
| `/setthreshold <item> <qty\|none>` | Update reorder threshold, or clear it with `none` to turn off this item's low-stock alert |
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
Damage/missing format includes the reporter and note. The damage/missing DM — and every escalation reminder for it — carries an inline **✅ Acknowledge** button (`ack:<alert_event_id>`). Tapping it on *any* copy sets `acknowledged_at` on that one `alert_events` row, answers `✅ Acknowledged.` as a toast, and removes that copy's button; tapping another copy afterwards answers `Already acknowledged.`. Only the active PIC may acknowledge — anyone else gets `Only the PIC can acknowledge alerts.`. (Milestone 9 replaced the earlier reply-to acknowledgment: Telegram message ids are only unique per chat and each reminder is a new message, so a reply to the original alert stopped matching once a reminder had gone out, and the match wasn't scoped to the PIC.) Low-stock alerts and requests carry no button — they don't escalate.

Escalation is checked on the same 60-second evaluator tick as low-stock — one scheduled job, not two. Each reminder resends the original alert text wrapped with a count, e.g. `🔁 Reminder (1/3) — ⚠️ DAMAGED — vernier_caliper x1, reported by Ali`, and only increments `escalation_count`/`last_notified_at` once the DM actually sends — a failed send (PIC hasn't `/start`ed) is retried the next tick instead of burning one of the 3 escalations on a DM that never arrived.

## 4a. Pending Actions (confirm-before-write)

Every command that writes to the ledger or another table — `/use`, `/restock`, `/request`, `/report`, `/additem`, `/setthreshold`, `/adduser`, `/count` — stages the write instead of performing it immediately. The handler parses and validates its args, resolves the item if there is one, builds a short human-readable prompt, and writes a `pending_actions` row keyed by the worker's `telegram_id` (one per sender; a second staged command overwrites the first). The prompt is sent with an inline **✅ Yes / ❌ No** keyboard. Nothing is written to the ledger, `items`, or `workers` until the worker confirms.

Two ways to confirm, both routed through the same per-action-type write function so there's exactly one write path:

- **Tap a button.** The Yes/No tap arrives as a `CallbackQueryHandler` update (`confirm:yes` / `confirm:no`), matched against the pending row by the sender's `telegram_id` *and* the id of the message the buttons live on — a stale button under an older, already-superseded prompt can never apply a newer staged action.
- **Reply `Y`/`N`** (case-insensitive), kept working as a fallback exactly as before — see §7's plain-text precedence.

Whichever path is used, the claim is atomic (an `DELETE ... RETURNING`, not a lookup then a delete), so a redelivered or double-tapped confirmation can never apply the same staged action twice. Rows older than ~2 minutes are treated as expired.

`/use` no longer special-cases the overshoot: every `/use` and `/restock` stages a confirm now, with the overshoot case getting its own warning wording ("⚠️ Only N left..."). `/request` and `/report` notify the PIC only once the worker actually confirms, not merely after they typed the command. `/additem`, `/setthreshold`, `/adduser`, and `/count` re-check the uniqueness/state conditions they validated at stage time again when applying (e.g. a duplicate item code, an already-registered `telegram_id`, `/count`'s delta against *live* stock) — staging and applying are no longer the same moment, so something could have changed in between.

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

Exact code match first. If no exact match: case-insensitive and underscore/space-insensitive match. If still nothing: simple similarity (edit distance or difflib) over active item codes, up to 5 plausible candidates.

- **Zero candidates:** "❓ No item '\<query\>'."
- **One candidate:** the existing text "did you mean \<code\>? Reply /use \<code\> 2" hint — a single guess is just as fast to retype as to tap, so this stays a text reply even for a command that would otherwise stage a confirmation.
- **Two to five candidates:** a DB-affecting command stages an inline-button picker instead ("Did you mean:" + one button per candidate) — the worker taps a candidate rather than retyping the whole command. Tapping resolves the item and moves straight into the normal Yes/No confirm step for the original command, editing the same message in place; it does not require a second round trip through typing. A read-only command (`/stock`) keeps using the single-suggestion text reply regardless, since it never stages anything.

This applies to every command that takes an item.

## 6a. Guided Flow, `/menu`, and Natural-Language Search (milestone 8)

`/menu` sends a role-aware inline keyboard (worker: Use/Request/Report/Help; PIC/admin additionally: Restock/Check Stock/Low Stock/Daily Digest) — tapping an action either runs the read-only command in place (`/low`, `/digest`, `/help`) or starts the guided flow below for `/use`, `/request`, `/report`, `/restock`, `/stock`. Every permission check is re-enforced in the callback handler itself, not just by hiding the button — a worker who somehow sends `menu:restock` still gets the "PIC only" reply.

**Hybrid, not a replacement.** `/use <item> <qty> [note]` (and `/restock`, `/request`, `/report`, `/stock`) still work exactly as before — typed commands and their parsing/validation/write logic (`handlers/ledger.py`, `handlers/reports.py`, `handlers/pic.py`) are untouched. Only a *bare* command with no arguments — or the matching `/menu` button — starts the guided flow instead.

**Guided flow shape** (same for use/request/restock; `/stock` stops after picking an item and shows its detail read-only; `/report` asks Damaged/Missing before searching):

```
search (type a name/size/code, or Cancel)
  -> pick (up to 10 item buttons, or Search Again/Cancel on no results)
  -> qty (buttons 1/2/3/Other quantity, or Cancel)
  -> note (type free text, or Skip/Cancel)
  -> hands off into the existing §4a Yes/No confirm — no separate write path
```

State lives in the same `pending_actions` table §4a uses (`action_type = 'guided'`, one row per sender, ~2-minute TTL, crash-survivable — never in-process/`ConversationHandler` state). Every step re-validates the tapped message's id against the row's `prompt_message_id` exactly like §4a's confirm buttons, so a stale button under a superseded step can't resume or corrupt a newer one. The flow never writes to the ledger itself: its last step calls the exact same `stage_and_send_confirm` helper a typed command calls, so there remains exactly one write path per action type.

Guided `/restock` and `/stock` are PIC/admin-only (matching `/stock`'s existing typed-command permission). Typed `/restock <item> <qty>` itself stays open to any worker — that is an intentional, pre-existing v1 trust-model decision (§2), not something this milestone changed.

**Natural-language item search** (`search_items` in `stockping/items.py`) — separate from §6's `resolve_item`, which typed commands keep using unchanged:

1. Exact active item code
2. Case-insensitive partial code
3. Case-insensitive full name match
4. Case-insensitive partial name match
5. `items.aliases` (a `TEXT[]`, empty by default) when an item has any
6. Multi-word token match across name words, regardless of order (`"6mm end mill"` matches `"Carbide End Mill 6mm 4 Flute"`)
7. Fuzzy suggestion-only fallback (difflib) only if nothing above matched at all

Always returns 0–10 candidates as buttons; never auto-selects, even for a single result — the worker always taps to confirm which item they mean.

`aliases` is owner-managed: the schema column exists (`items.aliases TEXT[] NOT NULL DEFAULT '{}'`) and `search_items` matches against it when non-empty, but no aliases are populated by application code. The PIC/owner adds them later via direct SQL (`UPDATE items SET aliases = ARRAY['coolant','cutting fluid'] WHERE code = '...'`) once they decide it's worth doing for specific items — there is no in-bot alias-management UI.

## 7. Implementation Notes

- python-telegram-bot v20+: handlers are `async def`; DB calls go through async psycopg only, via the shared `psycopg_pool.AsyncConnectionPool` (see `CLAUDE.md` → Database). No `asyncio.to_thread()` wrapping sync psycopg — one DB-access style in the whole codebase.
- Exactly one process may call `getUpdates` — never run two bot instances on one token.
- Unknown-senders check happens in a single `TypeHandler`/filter before command handlers — one gate, not per-command.
- Plain-text (non-command) messages go through one handler with fixed precedence: (1) sender has an in-progress guided flow (§6a) awaiting free text (a search query, a custom quantity, or a note) → guided-flow path; (2) else sender has a `pending_actions` row under ~2 min old and the text is `Y`/`N` → confirmation path (§4a's plain-text fallback); (3) else ignore. Alert acknowledgment is a button (§4), not plain text, so it isn't part of this chain. A pending row staged as `pick_item` (§6's item picker) or `guided` (§6a) has no Y/N meaning and is left untouched by the confirmation path — it can only be resolved by tapping a button (or, for a guided flow, by the matching free-text step above).
- `CallbackQueryHandler` updates (the inline Yes/No/pick buttons) are a separate Telegram update type from the plain-text `MessageHandler` above; the (1)/(2) precedence list is scoped to text messages only and never applies to, or interacts with, button taps. `registration_gate` branches on `update.callback_query` before its command/plain-text logic, so an unregistered/unknown sender's button tap is rejected the same way an unregistered command is — via `callback_query.answer(..., show_alert=True)` rather than a chat reply.
- All timestamps are TIMESTAMPTZ; the bot formats in a single configured timezone (site local).
- Every handler logs: telegram_id, command, resolved item, result. The ledger is the audit trail; logs are for debugging only.