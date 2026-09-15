# StockPing — Data Model (Rev 3.0)

## 1. Schema Overview

Seven tables. The `transactions` ledger is the heart of the system; `current_qty` on `items` is a derived cache maintained by a database trigger.

```
workers ────┐
            ├──▶ transactions ──▶ (trigger applies delta) ──▶ items
items ──────┘            │
                         └──▶ alert_events ──▶ item_alert_state
```

`pending_actions` and `digest_state` are scratch/singleton state outside the ledger path above — the former for the confirm-before-write flow every DB-affecting command goes through, the latter for the evaluator's once-a-day digest push.

## 2. Tables

### workers
| Column | Type | Notes |
|---|---|---|
| id | SERIAL PK | |
| telegram_id | BIGINT UNIQUE | Telegram's numeric user ID — the identity key |
| name | TEXT | Display name |
| role | TEXT | `worker` or `pic` |
| is_active | BOOLEAN | Deactivated workers are rejected |

### items
| Column | Type | Notes |
|---|---|---|
| id | SERIAL PK | |
| code | TEXT UNIQUE | Short identifier used in commands (e.g. `cutting_oil`) |
| name | TEXT | Full display name |
| unit | TEXT | litre, pcs, box… |
| current_qty | NUMERIC(10,2) NOT NULL DEFAULT 0 | **Derived — never written by application code** |
| reorder_threshold | NUMERIC(10,2) NOT NULL DEFAULT 0 | Evaluator fires when current_qty <= this |
| is_active | BOOLEAN | Retired items are hidden from commands |

Both qty columns are `NOT NULL`: a NULL in either makes `current_qty <= reorder_threshold` evaluate to NULL, and the item would silently never alert.

### transactions (append-only ledger)
| Column | Type | Notes |
|---|---|---|
| id | SERIAL PK | |
| item_id | FK → items.id | |
| worker_id | FK → workers.id | Who logged it |
| type | TEXT | One of: `use`, `restock`, `adjustment_up`, `adjustment_down`, `damage`, `missing`, `request` |
| qty | NUMERIC(10,2) | **Always positive** — direction comes from `type` |
| note | TEXT NULL | Optional free-text context |
| created_at | TIMESTAMPTZ | Default now() |

Rules: **no UPDATE, no DELETE, ever.** The application only INSERTs. Sign convention: `use`, `damage`, `missing`, `adjustment_down` subtract from stock; `restock`, `adjustment_up` add; `request` has no stock effect. `adjustment_up`/`adjustment_down` exist for physical-count corrections — `/count <item> <actual_qty>` (bot-spec.md §3) computes the delta from `current_qty` and writes whichever direction applies, so `qty` stays always-positive instead of needing a signed adjustment (KIV.md's now-settled item on this).

### alert_events
| Column | Type | Notes |
|---|---|---|
| id | SERIAL PK | |
| item_id | FK → items.id | |
| type | TEXT | `low_stock`, `damage`, `missing`, `request` |
| idempotency_key | TEXT UNIQUE | Format depends on `type` — see below |
| message | TEXT | What was sent to the PIC |
| acknowledged_at | TIMESTAMPTZ NULL | Set when PIC acknowledges (escalation timer) |
| escalation_count | INT NOT NULL DEFAULT 0 | Escalations sent so far; evaluator stops at 3 |
| last_notified_at | TIMESTAMPTZ | When the last DM went out (initial or escalation) — drives the 30-min escalation gap |
| telegram_message_id | BIGINT NULL | Message ID of the PIC DM; matched against `message.reply_to_message.message_id` to resolve which alert a reply acknowledges |
| created_at | TIMESTAMPTZ | |

**Idempotency key formats.** The column is UNIQUE across all types, so each key must be unique per *logical event*:

| Type | Key | Why |
|---|---|---|
| `low_stock` | `low_stock:<item_id>:<last_sent_at>` | One key per alert claim (see `item_alert_state`); a new episode or a 4-hour re-alert produces a new timestamp, so a new key |
| `damage` / `missing` | `damage:<transaction_id>` / `missing:<transaction_id>` | One key per report |
| `request` | `request:<transaction_id>` | One key per request |

**Never key a reported event by date.** `damage:<item>:<date>` would collide on the second damage report for the same item on the same day, and the unique constraint would silently drop it — the PIC would never hear about it.

### item_alert_state
| Column | Type | Notes |
|---|---|---|
| item_id | FK → items.id | |
| alert_type | TEXT | `low_stock` is the only type using this in v1 |
| last_sent_at | TIMESTAMPTZ NULL | When the last alert of this type was sent |
| is_armed | BOOLEAN NOT NULL DEFAULT true | Set false on alert; re-armed once stock recovers above threshold |

Primary key: `(item_id, alert_type)` — exactly one row per item per alert type. A row is created for each item at `/additem` time (or lazily with `INSERT ... ON CONFLICT DO NOTHING` before the claim below), so the claim always has a row to hit.

**Why re-arm, and not a plain date key.** A UNIQUE key of `low_stock:<item>:<date>` caps an item at one alert per calendar day, which silently loses the second genuine shortage: alert at 08:00 → PIC restocks at 09:00 → stock drops again at 15:00 → no alert, because the day's key is spent. Arming solves that: one alert per *low-stock episode*, re-armed when the item recovers, plus a 4-hour re-alert while it stays low.

**Evaluator, each tick:**

```sql
-- 1. Re-arm anything that recovered above threshold
UPDATE item_alert_state s SET is_armed = true
FROM items i
WHERE s.item_id = i.id AND s.alert_type = 'low_stock'
  AND NOT s.is_armed AND i.current_qty > i.reorder_threshold;

-- 2. Claim the right to alert — atomic; a returned row means "you send it"
UPDATE item_alert_state s SET is_armed = false, last_sent_at = clock_timestamp()
FROM items i
WHERE s.item_id = i.id AND s.alert_type = 'low_stock'
  AND i.is_active AND i.current_qty <= i.reorder_threshold
  AND (s.is_armed OR s.last_sent_at < now() - interval '4 hours')
RETURNING s.item_id, s.last_sent_at, i.code, i.unit, i.current_qty, i.reorder_threshold;
```

The claim is a single atomic statement, so two ticks — or two processes — can never both send for the same episode. Insert the `alert_events` row in the same transaction as the claim, then send the DM and store `telegram_message_id`. A crash between commit and send loses that one alert; the 4-hour re-alert bounds the gap.

**`clock_timestamp()`, not `now()`, for `last_sent_at`.** `now()` is fixed for the lifetime of the enclosing transaction (it's `transaction_timestamp()`), so two claims issued inside one transaction would get an identical `last_sent_at` and therefore an identical `low_stock:<item_id>:<last_sent_at>` idempotency key — the second claim's alert insert would silently collide with the first. `clock_timestamp()` always reflects real statement-execution time regardless of transaction boundaries. The 4-hour cooldown comparison above still uses `now()`, which is fine there — it only needs to be stable *within* one evaluator tick, not across ticks.

### pending_actions
| Column | Type | Notes |
|---|---|---|
| telegram_id | BIGINT PK | Worker's Telegram ID — one pending action per sender |
| action_type | TEXT | `use`, `restock`, `request`, `report`, `additem`, `setthreshold`, `adduser`, `count`, or `pick_item` |
| payload | JSONB | Whatever the action needs to write (item id, qty, etc. — shape depends on `action_type`) |
| prompt | TEXT | The Yes/No (or "did you mean") text last shown to the sender |
| prompt_message_id | BIGINT NULL | The Telegram message id the inline buttons live on |
| created_at | TIMESTAMPTZ | Default now() — rows older than ~2 min are treated as expired |

Generalizes what was originally a single-purpose `pending_confirmations` table (only ever staged a `/use` overshoot) into one that stages *every* DB-affecting command's write, confirmed via an inline Yes/No keyboard or a plain-text `Y`/`N` fallback (bot-spec.md §4a). No FK to `items`: the item id, when there is one, lives inside `payload`, since this is 2-minute scratch state rather than a durable reference — an item deactivated between staging and confirming is handled as a plain not-found, not a crash.

`prompt_message_id` exists specifically to stop a stale button from applying a newer staged action: since a new command overwrites the previous pending row but doesn't delete the old prompt message from the chat, a sender who stages `/use`, then stages `/restock` before confirming the first, could otherwise scroll up and tap the `/use` message's still-live Yes button and have it silently apply the `/restock` staged underneath it. Requiring the button-tap confirm path's claim to match `prompt_message_id` exactly closes this (the plain-text `Y`/`N` fallback has no message to match against, so it's omitted there).

Rule: written when a command needs to write and the worker hasn't confirmed yet; removed atomically (`DELETE ... RETURNING`, not a lookup then a delete — see the claim query in `stockping.pending_actions.claim_pending_action`) on confirm, decline, timeout, or superseded by a new pending action from the same sender. The atomic claim means a redelivered or double-tapped callback can never apply the same staged action twice. Scratch state, not ledger — never referenced by `transactions`.

### digest_state
| Column | Type | Notes |
|---|---|---|
| id | SMALLINT PK, `CHECK (id = 1)` | Single row, always id 1 |
| last_sent_on | DATE NULL | The site-local date `/digest` was last auto-pushed on |

`KIV.md`'s now-settled "`/digest` is pull-only" decision (option b): the evaluator also pushes `/digest`'s content once a day at 07:00 `SITE_TZ`, riding the existing 60-second tick instead of a second scheduled job (`architecture.md` §3). This row is the only state that push needs — if `last_sent_on` isn't today (site-local), and it's past 07:00, push and update it. A failed send (PIC hasn't `/start`ed) leaves the row untouched so the next tick retries instead of skipping the day.

## 3. Stock Derivation (source of truth: database trigger)

`current_qty` is maintained by an AFTER INSERT trigger on `transactions` that applies the new row's delta. Applications never write it.

```sql
CREATE OR REPLACE FUNCTION apply_stock_delta() RETURNS trigger AS $$
BEGIN
  UPDATE items SET current_qty = current_qty + (CASE
    WHEN NEW.type IN ('restock', 'adjustment_up') THEN NEW.qty
    WHEN NEW.type IN ('use', 'damage', 'missing', 'adjustment_down') THEN -NEW.qty
    ELSE 0
  END)
  WHERE items.id = NEW.item_id;
  RETURN NEW;
END $$ LANGUAGE plpgsql;

CREATE TRIGGER on_transaction_insert
AFTER INSERT ON transactions
FOR EACH ROW EXECUTE FUNCTION apply_stock_delta();
```

**Why a delta and not a full re-SUM.** `current_qty` on the right-hand side refers to the target row, so Postgres re-reads it after taking the row lock — concurrent inserts against the same item serialize correctly. A trigger that instead recomputed `SELECT SUM(...) FROM transactions` would be unsafe under Postgres's default READ COMMITTED: a second concurrent insert's subquery cannot see the first transaction's uncommitted ledger row, so it would compute a total missing that write and overwrite `current_qty` with it. Two workers running `/use` on the same item at the same moment is ordinary shop-floor usage, so this is a live hazard, not a theoretical one. The delta form is also O(1) per insert instead of O(n). It is safe *only* because the ledger is append-only — with no UPDATEs or DELETEs, nothing can invalidate a running total.

Equivalent reference formula — the invariant tests assert against it by recomputing from the ledger:

```
current_qty = SUM(+qty for restock/adjustment_up) - SUM(qty for use/damage/missing/adjustment_down)
```

Optional guard trigger (recommended): reject direct UPDATE/INSERT of `current_qty` on `items` except by `apply_stock_delta()`, so no code path can bypass the ledger.

## 4. Indexes

```sql
CREATE INDEX idx_transactions_item_created ON transactions (item_id, created_at DESC);
CREATE INDEX idx_transactions_worker ON transactions (worker_id);
CREATE INDEX idx_alert_events_message ON alert_events (telegram_message_id);
```

`idempotency_key`'s uniqueness comes from the inline `UNIQUE` on the column itself (§2) — no separate index statement needed. There's deliberately no index backing the low-stock scan: at the scale this runs at (a few hundred items), the evaluator's `is_active AND current_qty <= reorder_threshold` scan is a full read of `items` either way, so a partial index there would carry maintenance cost for zero benefit.

## 5. Example Rows

| item | type | qty | effect on current_qty |
|---|---|---|---|
| cutting_oil | restock | 10 | +10 |
| cutting_oil | use | 2 | −2 (→ 8, below threshold 10) |
| cutting_oil | adjustment_up | 5 | +5 (physical count found more) |
| cutting_oil | adjustment_down | 2 | −2 (physical count found less) |
| cutting_oil | damage | 1 | −1 |
| cutting_oil | request | 3 | 0 (no stock effect) |

## 6. Schema Management

The schema lives in `schema.sql` and is applied with `psql -d stockping -f schema.sql`. No migration tool in v1 — the schema is fixed before build. If v2 schema changes become routine, adopt Alembic or uv-compatible migration tooling at that point.