# StockPing

Telegram bot for shop-floor inventory tracking. Workers log item usage/requests/damage via bot; the PIC gets low-stock and damage alerts. Internal-use tool, v1 is bot-only (no web dashboard).

## Stack

- Python 3.12 (uv-managed), python-telegram-bot v20+ (async)
- PostgreSQL (psycopg 3, **async**, plain SQL — no ORM); one shared `psycopg_pool.AsyncConnectionPool` for handlers and the evaluator
- APScheduler for the 60-second evaluator
- uv in project mode: dependencies live in pyproject.toml + uv.lock
- Full specs live in `docs/` — read `docs/prd.md`, `docs/data-model.md`, `docs/bot-spec.md`, and `docs/architecture.md` before writing any code

## Commands

```
uv add <package>                # install a dependency
uv add --dev pytest             # install a dev dependency
uv run pytest                   # run tests, must pass before every commit
uv run python -m stockping      # run the bot
psql -d stockping -f schema.sql # initialize/reinit the database (dev only — never on prod, it DROPs every table)
```

Production runs from the `prod` branch on an Oracle Cloud Always Free VM (Ubuntu, Pay As You Go account) under systemd — scripts and units in `deploy/`, runbook in `docs/deployment.md`. Schema changes after go-live must ship as hand-written, non-destructive `ALTER`s; `deploy/update.sh` refuses to restart when `schema.sql` changed.

Always run code through `uv run` — it selects the project environment automatically. Never use bare `pip install` in this project; it bypasses the lockfile and `uv sync` will remove those packages.

`uv run pytest` needs `TEST_DATABASE_URL` set to a disposable local Postgres (see `.env.example`) — without it, DB-backed tests skip with a clear reason instead of failing. Never point it at the same database as `DATABASE_URL`: `tests/conftest.py` runs `schema.sql`'s `DROP TABLE ... CASCADE` against it every session.

## Project Layout

```
src/stockping/
├── __main__.py       # entry point: builds the Application, runs polling
├── config.py         # env var loading (Config.from_env())
├── db.py              # AsyncConnectionPool factory
├── workers.py          # queries against one table — the pattern for items.py, transactions.py, etc.
└── handlers/
    ├── basic.py        # /start, /help, and the shared registration_gate
    └── ...              # one module per command group, added as milestones land
tests/
├── conftest.py         # schema-once + rollback-per-test fixtures
└── test_*.py
schema.sql               # single source of truth for the DB schema
```

One repo module per table (`workers.py` now; `items.py`, `transactions.py`, `alert_events.py` etc. as later milestones need them) — don't fold query logic into handlers.

## Architecture (v1 — one process)

```
Telegram (workers + PIC) ──▶ Python process
                             ├── Bot handlers (long polling)
                             └── Evaluator task (every 60s: low-stock + escalation check)
                                        │
                                        ▼
                                  PostgreSQL
```

- Everything runs in ONE async process. The bot loop and the evaluator share one event loop.
- Damage/missing reports and requests notify the PIC immediately in the bot handler (no evaluator).
- Low-stock alerts go through the evaluator: one alert per low-stock episode, re-armed when stock recovers above threshold, plus a 4-hour re-alert while it stays low. The same tick re-notifies unacknowledged damage/missing reports every 30 min (max 3 escalations).

## Hard Constraints

- NEVER update or delete rows in `transactions` — it is an append-only ledger.
- Every stock change is an INSERT into `transactions` first. Applications never write `current_qty` directly; the Postgres trigger on `transactions` maintains it.
- The trigger applies an incremental delta (`current_qty + NEW.qty`, signed by type) — never change it to re-SUM the ledger. A full recompute loses concurrent writes under READ COMMITTED. See `docs/data-model.md` §3.
- `qty` is always a positive number. Direction comes from the transaction `type` (`use`/`damage`/`missing`/`adjustment_down` = subtract, `restock`/`adjustment_up` = add, `request` = no effect).
- `current_qty` may go negative by design (`/use` exceeding stock, after a Y/N confirm) — never add a guard that blocks a transaction for insufficient stock; a negative balance is a signal to investigate, not an error to prevent.
- Alert notifications use an idempotency key so a retry never double-notifies. Reported events (damage/missing/request) key on the transaction id; low-stock keys on the alert claim. Never key on the date — two reports for one item on one day would collide and the second would be silently dropped.
- All secrets (bot token, DB password) come from environment variables, never hardcoded.
- Named env vars: `TELEGRAM_BOT_TOKEN`, `DATABASE_URL`, `SITE_TZ` (site-local timezone — used for cooldown windows and all displayed timestamps).

## Database

- Schema is created from `schema.sql` — run it directly with psql; no migration tool in v1.
- Tables: workers, items, transactions (append-only), alert_events, item_alert_state, pending_actions, digest_state.
- DB access: one `psycopg_pool.AsyncConnectionPool` opened at startup and shared by bot handlers and the evaluator. Every query goes through `async with pool.connection() as conn:` — never sync psycopg, never `asyncio.to_thread()` wrapping it. One pool, one style, everywhere in the codebase.
- Open design questions that aren't settled yet live in `KIV.md` — check it before building anything it touches.
- `items.reorder_threshold` is nullable: `NULL` means "no low-stock alert for this item" (`/additem`/`/setthreshold`'s `none` keyword), for items that routinely sit at 0 qty and aren't restocked on a schedule. Every SQL comparison against it is NULL-safe already; Python code reading `Item.reorder_threshold` must guard for `None` unless an upstream SQL filter already guarantees it's set (see `docs/data-model.md`'s `items` section).

## Gotchas

- python-telegram-bot v20+ is fully async: handlers are `async def`. All DB access goes through async psycopg (see Database section) — don't reach for `asyncio.to_thread()` for DB calls, that's the pattern this project specifically avoids.
- Only ONE process may call `getUpdates` at a time — don't run two bot instances against the same token.
- Item lookup (exact code → case/underscore-insensitive → fuzzy match; see `docs/bot-spec.md` §6) is one shared resolver used by every command that takes an item — don't reimplement matching per-handler. `resolve_item` (typed commands) and `search_items` (guided flow's natural-language search, milestone 8, bot-spec.md §6a) are deliberately separate functions with different jobs — don't merge them.
- `handlers/guided.py`'s guided flows never write to the ledger or another table directly: every flow hands off into `stage_and_send_confirm`/`handlers/confirm.py`, the exact same Yes/No mechanism typed commands use. If you add a new guided flow, wire it the same way — don't give it its own apply/write path.

## Testing

Tests run against a real Postgres database built from `schema.sql` once per session; each test runs inside a transaction that's rolled back at teardown (a `conftest.py` fixture), so triggers and constraints are exercised for real with no per-test cleanup.

## Current Milestone

1. Bot skeleton: /start, /help, worker registration table wired to Postgres
2. Ledger + /use, /restock commands
3. /request, /report (damage/missing) + immediate PIC notifications
4. Evaluator: low-stock check + cooldown
5. PIC commands: /low, /stock, /digest
6. /list [search] (FR-5, bot-spec.md §2)
7. Confirm-before-write (Yes/No inline buttons, all DB-affecting commands) + multi-candidate item picker (bot-spec.md §4a, §6)
8. Role-aware inline `/menu` + guided (tap-driven) `/use`, `/request`, `/report`, `/restock`, `/stock` when invoked with no arguments; natural-language item search (`search_items`) with an owner-managed, not-yet-populated `aliases` column (bot-spec.md §6a)