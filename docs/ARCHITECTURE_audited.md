# StockPing — Architecture Map (as built)

This document describes what the code **actually does** on branch `mile-9-corrections` (milestone 8 plus the audit C1–C5 fixes), traced from the source rather than the specs. Where the code and the design docs in `docs/` differ, this file follows the code and says so. A new developer should be able to read this top to bottom and know where every message goes.

---

## 1. One-paragraph summary

StockPing is a single Python 3.12 process running python-telegram-bot v22 (async, long polling) plus a 60-second background job, sharing one `psycopg_pool.AsyncConnectionPool` to a local PostgreSQL. Workers and one PIC (Person-In-Charge) talk to the bot in private chat. Every stock-changing action is **staged first** in a scratch table (`pending_actions`), confirmed with an inline ✅ Yes / ❌ No button, and only then **appended** to an immutable ledger (`transactions`). A Postgres trigger turns each ledger insert into a delta on `items.current_qty`. Damage/missing/request reports DM the PIC right after the write. A background "evaluator" job raises low-stock alerts, repeats unacknowledged damage/missing alerts, and pushes a daily digest.

```
 Telegram servers
   ▲        │ getUpdates (long poll)
   │        ▼
 ┌─────────────────────────── one Python process, one asyncio loop ───────────────────────────┐
 │  Application (PTB v22, updates processed one at a time: max_concurrent_updates = 1)         │
 │    group -1: registration_gate  ── looks up sender in `workers`, stores it in user_data     │
 │    group  0: CommandHandlers / CallbackQueryHandlers / one plain-text MessageHandler        │
 │                                                                                            │
 │  JobQueue (APScheduler) ── evaluator_tick every 60 s                                       │
 │                                                                                            │
 │  bot_data["pool"]  = AsyncConnectionPool(autocommit=True, row_factory=dict_row)            │
 │  bot_data["config"] = Config(token, database_url, site_tz)                                 │
 └────────────────────────────────────────────┬───────────────────────────────────────────────┘
                                              ▼
                                        PostgreSQL
            workers · items · transactions (append-only) · alert_events · item_alert_state
                               · pending_actions (scratch) · digest_state (singleton)
```

---

## 2. Module map

| Layer | File | Responsibility |
|---|---|---|
| Entry | `src/stockping/__main__.py` | Builds the `Application`, registers every handler (lines 73–93), schedules `evaluator_tick` (line 95), opens/closes the pool in `post_init`/`post_shutdown`, starts polling. |
| Config | `config.py` | `Config.from_env()` — `TELEGRAM_BOT_TOKEN`, `DATABASE_URL` required; `SITE_TZ` defaults to UTC. |
| DB | `db.py` | Creates the shared pool. **Autocommit is on** (`db.py:24`), so every statement commits on its own unless the caller opens `conn.transaction()`. Only the evaluator's low-stock claim does (§8). |
| Repositories (one per table) | `workers.py`, `items.py`, `transactions.py`, `alert_events.py`, `item_alert_state.py`, `pending_actions.py`, `digest_state.py` | Plain parameterised SQL + frozen dataclasses. No handler logic. |
| Handlers | `handlers/basic.py` | `registration_gate`, `/start`, `/help`. |
| | `handlers/ledger.py` | `/use`, `/restock` staging + `apply_use`, `apply_restock`. |
| | `handlers/reports.py` | `/request`, `/report` staging + `apply_request`, `apply_report` + `_notify_pic`. |
| | `handlers/pic.py` | PIC-only `/low`, `/stock`, `/digest` (read-only) and `/additem`, `/setthreshold`, `/adduser`, `/count` (staged) + their `apply_*`. |
| | `handlers/catalog.py` | `/list [search]` (read-only, any worker). |
| | `handlers/keyboards.py` | `stage_and_send_confirm`, `stage_item_picker`, Yes/No and pick keyboards. Split out to avoid an import cycle with `confirm.py`. |
| | `handlers/confirm.py` | The **only** place writes happen: `confirm_callback` (buttons), `confirmation_reply` (plain-text Y/N fallback), `_APPLY_FNS` dispatch table. |
| | `handlers/guided.py` | `/menu`, the button-driven flows, and the `*_command_entry` wrappers that choose typed vs guided. |
| | `handlers/alerts.py` | `ack_callback` (the PIC's ✅ Acknowledge button) and `plain_text_reply`, the single text dispatcher: guided step → Y/N confirm → ignore. |
| | `handlers/common.py` | Pure parsing/formatting helpers and shared reply strings. |
| Background | `evaluator.py` | `evaluator_tick`: low-stock claim + DM, damage/missing escalation, daily digest push. |
| Schema | `schema.sql` | Drop-and-recreate DDL, the stock trigger, and the guard trigger. No migrations. |

Dependency direction: `handlers/*` → repositories → psycopg. `confirm.py` imports every `apply_*`; the command modules import only `keyboards.py`, never `confirm.py`.

---

## 3. Data model in one screen

| Table | Kind | Key facts |
|---|---|---|
| `workers` | reference | `telegram_id` unique. `role ∈ {worker, pic}`. A partial unique index allows **at most one active PIC** (`schema.sql:29`). Deactivation (`is_active=false`) locks the user out on their next message. |
| `items` | reference + cache | `code` unique. `current_qty NUMERIC(10,2)` is a **derived cache**: only the trigger writes it. `reorder_threshold` is nullable (NULL = never low-stock alert). `aliases TEXT[]` exists but no application code writes it. |
| `transactions` | append-only ledger | `type ∈ {use, restock, adjustment_up, adjustment_down, damage, missing, request}`, `qty > 0` always. Direction comes from `type`. The application never UPDATEs or DELETEs here. |
| `alert_events` | log + delivery state | One row per PIC notification. `idempotency_key` is unique (`damage:<txn_id>`, `request:<txn_id>`, `low_stock:<item_id>:<claim_ts>`). Tracks `telegram_message_id`, `acknowledged_at`, `escalation_count`, `last_notified_at`. |
| `item_alert_state` | evaluator state | One row per `(item, 'low_stock')`: `is_armed`, `last_sent_at`. |
| `pending_actions` | scratch | **One row per Telegram user**, overwritten by each new staged action, expires after 2 minutes (`pending_actions.py:23`). Holds `action_type`, a JSONB `payload`, and the `prompt_message_id` its buttons live on. |
| `digest_state` | singleton | `last_sent_on` date for the daily digest push. |

### The two triggers (`schema.sql:166–199`)

1. `apply_stock_delta` (AFTER INSERT on `transactions`): `UPDATE items SET current_qty = current_qty ± NEW.qty`. The delta form is safe when two workers write at the same time because the UPDATE re-reads the row after it takes the row lock. A full `SUM()` recompute would not be safe under READ COMMITTED.
2. `guard_items_current_qty` (BEFORE UPDATE on `items`): rejects any change to `current_qty` unless it comes from inside another trigger (`pg_trigger_depth() >= 2`). Application code therefore **cannot** bypass the ledger by UPDATE. (It does not guard `INSERT INTO items (..., current_qty)`, which the tests use to seed fixtures.)

Invariant the tests assert: `items.current_qty == Σ(+restock, +adjustment_up, −use, −damage, −missing, −adjustment_down)` over that item's ledger rows.

---

## 4. Request lifecycle: every update goes through the same pipeline

```
Update arrives
  │
  ├─ group -1  registration_gate (basic.py:46)
  │     • SELECT worker by telegram_id AND is_active  → context.user_data["worker"] (or None)
  │     • callback from unknown user  → toast "not registered", stop
  │     • command from unknown user (other than /start, /help) → reply "not registered + your ID", stop
  │     • plain text from anyone → passes through (downstream handlers check worker themselves)
  │
  └─ group 0   first matching handler:
        CommandHandler("/use" …)                    → guided.use_command_entry (etc.)
        CallbackQueryHandler ^(confirm|pick):       → confirm.confirm_callback
        CallbackQueryHandler ^ack:\d+$             → alerts.ack_callback (PIC only)
        CallbackQueryHandler ^menu:                 → guided.menu_callback
        CallbackQueryHandler ^(use|request|report|restock|stock|search):  → guided.guided_callback
        MessageHandler(TEXT & ~COMMAND)             → alerts.plain_text_reply
```

PTB processes updates **one at a time** by default (`max_concurrent_updates=1`), so two handlers never interleave inside this process. The evaluator job does run concurrently with handlers, but it never inserts ledger rows.

---

## 5. Trace: `/use cutting_oil 2 line A`, from message to ledger row

| # | Where | What happens | DB effect |
|---|---|---|---|
| 1 | `basic.py:46` `registration_gate` | Sender resolved to `Worker(id=…, role='worker')`. | `SELECT … FROM workers` |
| 2 | `guided.py:298` `use_command_entry` | `context.args` is non-empty, so it takes the typed path (no args → guided flow, §6). | — |
| 3 | `ledger.py:80` `use_command` | `parse_item_qty_note` → `("cutting_oil", "2", "line A")`. `parse_qty` → `Decimal("2")`. Rejects non-numeric and ≤ 0. | — |
| 4 | `items.py:160` `resolve_item` | Exact code match first. If that fails: normalised (case/space/underscore) match. If that fails: `difflib` over active codes (cutoff 0.6, up to 5). **1 fuzzy hit** → text "Did you mean X? Reply /use X 2". **2–5 hits** → `stage_item_picker` (`pick_item` row + one button per code). | `SELECT … FROM items` |
| 5 | `ledger.py:114` | Builds the prompt from the stock level at staging time: "Use 2 litre cutting_oil, leaving 6 litre?" or, when stock would go negative, "⚠️ Only 1 left. Use 2 … anyway (1→-1)?" | — |
| 6 | `keyboards.py:35` `stage_and_send_confirm` | (a) Upsert the `pending_actions` row (`action_type='use'`, payload `{item_id, item_code, qty:"2", note}`), which **replaces** any earlier pending row for this user. (b) Send the prompt with ✅/❌ buttons. (c) Store the sent message's id in `prompt_message_id`. | `INSERT … ON CONFLICT DO UPDATE`, then `UPDATE pending_actions` |
| 7 | *(worker taps ✅ Yes)* `confirm.py:157` `confirm_callback` | `claim_pending_action(telegram_id, prompt_message_id=<tapped msg>)`: one `DELETE … WHERE created_at > now()-2min AND prompt_message_id = … RETURNING *`. A stale button, a double tap or an expired row all get **no row back**, so nothing is applied twice. That case answers with an "expired or already used" **toast only**, never editing the message, so a double tap can't overwrite the first tap's success text. | `DELETE … RETURNING` (commits immediately) |
| 8 | `confirm.py:90` → `ledger.py:183` `apply_use` | Looked up through the `_APPLY_FNS` dispatch table. | — |
| 9 | `transactions.py:47` `insert_transaction` | `INSERT INTO transactions (…, type='use', qty=2)`. The trigger runs inside the same statement: `items.current_qty -= 2`. Then it re-SELECTs the item to report the new level. | 1 ledger row + trigger UPDATE, committed |
| 10 | `confirm.py:215` | Edits the prompt message to "✅ Recorded: 2 litre cutting_oil used. Remaining: 6 litre." (removing the buttons). | — |
| 11 | *(≤ 60 s later)* `evaluator.py:63` | If `current_qty ≤ reorder_threshold`, the evaluator claims and sends a low-stock alert (§8). The `/use` handler never alerts directly. | see §8 |

Replying `Y` / `N` in plain text instead of tapping reaches the same `_apply_and_reply` through `confirmation_reply` (`confirm.py:221`), which skips the message-id check.

---

## 6. Guided flow: `/use` with no arguments (or `/menu` → 📦 Use Item)

All guided state lives in the same one-row-per-user `pending_actions` table with `action_type='guided'` and `payload.step`:

```
/use (no args) or menu:use
   └─ step=search      bot: "Type an item name, size, or code…"   [Cancel]
        (text) ─ search_items(q) → 0 hits: new message "No item found…" [Search Again][Cancel]
                                   (its id becomes prompt_message_id, so those buttons work)
                                 → 1–10 hits: new message with one button per item
   └─ step=pick        tap  use:item:<id>   (id must be in payload.candidate_ids)
   └─ step=qty         tap  use:qty:1|2|3   or  use:qty:other → step=qty_text → (text) number
   └─ step=note        (text) note  or  tap use:note:skip
   └─ _finalize (guided.py:336) → stage_and_send_confirm(action_type='use', …)
                       ── from here on it is identical to steps 6–10 of §5
```

- Every button checks `query.message.message_id == pending.prompt_message_id` (`guided.py:402`), so buttons on superseded messages answer "expired".
- `/report` adds a `report_type` step (Damaged / Missing) before search. `/stock` ends at `pick` and shows the item detail read-only.
- Guided `/restock` and `/stock` are PIC-only (`guided.py:107`), but **typed** `/restock` is open to every worker (a documented v1 trust decision).
- The guided flow never writes to the ledger. It only ever finishes in `stage_and_send_confirm`.

### Item search: three different implementations

| Function | Used by | Semantics |
|---|---|---|
| `resolve_item` (`items.py:160`) | every typed command, the typed picker | exact code → normalised code → difflib on codes. Returns one item, one suggestion, or 2–5 candidates. |
| `search_items` (`items.py:190`) | guided flows | ranked SQL: exact code / partial code / exact name / partial name / alias. Then an AND-of-tokens match on name. Then difflib on code+name. Up to 10 results, never auto-selects. |
| `list_items` (`items.py:89`) | `/list` | `code ILIKE %q% OR name ILIKE %q%`. |

---

## 7. Trace: `/report damaged vernier_caliper 1 dropped` (reported events)

Staging is the same as §5. On ✅ Yes, `apply_report` (`reports.py:269`) runs:

1. `insert_transaction(type='damage')`. Committed, and stock drops by 1.
2. `_notify_pic` (`reports.py:106`): `get_active_pic`. No PIC → log a warning and return.
3. `insert_alert_event(idempotency_key='damage:<txn_id>')` with `ON CONFLICT DO NOTHING`. If the key already exists, no DM is sent.
4. `bot.send_message(pic.telegram_id, "⚠️ DAMAGED — vernier_caliper x1, reported by Ali: \"dropped\"", reply_markup=[✅ Acknowledge → ack:<alert_event_id>])`. Requests are sent without the button (they don't escalate).
5. `set_alert_event_message_id(event.id, sent.message_id)` stores the delivered message's id. This is informational: `NULL` means the send never succeeded.
6. The worker sees "🛠️ Recorded … PIC notified."

A Telegram error in step 4 is logged and swallowed. The ledger row stays. `/request` follows the same path with `type='request'` (no stock effect).

---

## 8. The evaluator (`evaluator.py:184`, every 60 s, one pooled connection)

```
evaluator_tick
 ├─ pic = get_active_pic()           (None → every sub-check skips)
 ├─ run_low_stock_check
 │    BEGIN (explicit conn.transaction())
 │      ensure_alert_state_rows()    INSERT … ON CONFLICT DO NOTHING (one per active item)
 │      rearm_recovered_items()      is_armed=true where current_qty > threshold
 │      claim_low_stock_alerts()     atomic UPDATE … RETURNING:
 │                                     is_armed=false, last_sent_at=clock_timestamp()
 │                                     WHERE low AND (is_armed OR last_sent_at < now()-4h)
 │      for each claim: insert_alert_event('low_stock:<item>:<ts>')
 │    COMMIT                         (any failure rolls the claims back → retried next tick)
 │    for each new event: send DM → store message id      (network I/O outside the transaction)
 ├─ run_escalation_check
 │    damage/missing events: unacknowledged, escalation_count < 3, last_notified ≥ 30 min ago
 │    → send "🔁 Reminder (n/3) — <original>" + [✅ Acknowledge → ack:<same alert id>]
 │    → record_escalation (count+1, latest message id)
 └─ run_daily_digest_push
      after 07:00 SITE_TZ, if digest_state.last_sent_on ≠ today → build /digest text → DM → mark sent
```

Resulting alert behaviour: one low-stock alert per low-stock *episode*, re-armed when stock recovers above threshold, with a reminder every 4 h while it stays low. Damage/missing reports get up to 3 reminders 30 min apart, then appear in the digest as "unacknowledged". Requests get no reminders.

The pool is in autocommit mode, so the low-stock step opens its transaction explicitly: the claim and its alert row commit together or not at all. The DM goes out only after the commit. A failed send leaves the alert row with `telegram_message_id IS NULL` and no retry until the 4-hour re-alert (open item C6 in `docs/audit-mile9.md`). If the transaction itself raises, the exception reaches `evaluator_tick`'s outer handler, and that tick's escalation and digest steps are skipped until the next tick, 60 s later.

---

## 9. Acknowledging an alert

Every damage/missing DM **and every reminder for it** carries an inline **✅ Acknowledge** button with `callback_data = "ack:<alert_event_id>"` (`keyboards.build_ack_keyboard`). `alerts.ack_callback`:

1. Rejects anyone who isn't the PIC (`worker.role != "pic"`) with an alert popup. Unregistered senders are already stopped by the gate.
2. Runs `UPDATE alert_events SET acknowledged_at=now() WHERE id=%s AND acknowledged_at IS NULL RETURNING …` (`alert_events.acknowledge_alert_event`).
3. Answers with a toast: "✅ Acknowledged." or, if another copy was already tapped, "Already acknowledged."
4. Removes that copy's button and leaves the alert text in place. A double-tap's no-op edit (`BadRequest`) is swallowed.

The row is identified by the alert id, so it doesn't matter which copy the PIC taps (original or any reminder) or in which chat. Telegram message ids are only unique per chat and each reminder is a new message, which is why the earlier reply-to matching was replaced. Low-stock alerts and requests have no button because they don't escalate. Alerts sent **before** this change have no button: they run out their 3 reminders (the reminders do carry the button) or end up in the digest.

---

## 10. Plain-text precedence (`alerts.py:77`)

1. Sender has a `guided` row at step `search`, `qty_text` or `note` → consume as that step.
2. Text is exactly `Y`/`N` and the sender has a non-guided, non-picker pending row → confirm/cancel.
3. Anything else → **silently ignored** (no reply). This now includes a PIC replying to an alert in text. Acknowledgement is the button.

---

## 11. Failure behaviour (as implemented)

| Failure | What happens |
|---|---|
| DB error while staging | Handler catches it and replies "⚠️ Couldn't record that — please try again". Nothing staged. |
| DB error inside `apply_*` | The pending row was already deleted by the claim, so the worker must re-issue the command. Nothing is written twice. |
| PIC has never pressed /start | DMs raise `Forbidden`, which is logged. Damage/missing reports are retried by the escalation loop. Low-stock is retried only at the next 4-hour re-alert. Requests are not retried. |
| DB error during the low-stock claim | The whole claim transaction rolls back, nothing is disarmed, and the next tick retries. |
| Process crash | Anything already committed survives (ledger, pending rows, alert state). An in-flight DM may be lost (see §8). systemd restart is the intended supervisor (not in the repo). |
| Telegram redelivers an update | Confirmations are safe (atomic claim). Re-staging a prompt is harmless because it still needs a tap. |
| Unhandled exception in a handler with no try/except (`menu_callback` low/digest, the pool acquire in `confirm_callback`) | No `application.add_error_handler` is registered. PTB logs it and the user's button keeps spinning until Telegram times out. |

---

## 12. Where to make common changes

| Change | Touch |
|---|---|
| New stock-affecting command | Staging handler (parse → `resolve_item` → `stage_and_send_confirm`), an `apply_*` function, register it in `confirm._APPLY_FNS` + `_CANCELLED_TEXT_BY_ACTION`, add the `action_type` to the `pending_actions` CHECK in `schema.sql`, and add the `CommandHandler` in `__main__.py`. |
| New transaction type | `schema.sql` CHECK + the `CASE` in `apply_stock_delta`, `pic._DIGEST_TYPE_ORDER`/labels, and `build_stock_reply`'s sign logic. |
| New alert type | `alert_events.type` CHECK, the idempotency-key format, and (if it should repeat) `get_events_due_for_escalation`. |
| Schema change on a live DB | There is no migration tool. Write a hand-applied `ALTER` and update `schema.sql` to match (`docs/progress.md` records past schema drift). |

## 13. Running it

```
uv sync
psql -d stockping -f schema.sql               # destructive: drops all tables first
cp .env.example .env                          # TELEGRAM_BOT_TOKEN, DATABASE_URL, SITE_TZ
uv run python -m stockping
TEST_DATABASE_URL=… uv run pytest             # 355 tests; DB tests use a real Postgres, rolled back per test
```
