# StockPing

**A Telegram bot for shop-floor inventory tracking.** Workers log what they
use, restock, request or find damaged straight from Telegram. The person in
charge (PIC) gets low-stock and damage alerts automatically, and every
change is kept in an append-only ledger. There's no app to install and no
website to open.

Built for a small CNC/tooling workshop, where stock levels lived in
people's heads and on paper, so shortages were found too late and nobody
could tell who used what.

![Python](https://img.shields.io/badge/python-3.12-blue)
![python-telegram-bot](https://img.shields.io/badge/python--telegram--bot-22-blue)
![PostgreSQL](https://img.shields.io/badge/PostgreSQL-16%2B-336791)
![tests](https://img.shields.io/badge/tests-357%20passing-brightgreen)
![hosting](https://img.shields.io/badge/hosting-%240%2Fmonth-success)

<!-- Demo: add a screenshot or short GIF of the /menu flow and a PIC alert here, e.g.
![StockPing demo](docs/img/demo.gif) -->

---

## What it does

**Workers** (from Telegram):

| Command | What it does |
|---|---|
| `/menu` | Tap-driven menu. Every action below works without typing syntax |
| `/use <item> <qty> [note]` | Log consumption |
| `/restock <item> <qty> [note]` | Log a delivery |
| `/request <item> <qty> [note]` | Ask for an item. The PIC is notified immediately |
| `/report <damaged\|missing> <item> <qty> [note]` | Report damage or loss. The PIC is notified immediately, and reminded if they don't acknowledge |
| `/list [search]` | Browse and search the catalog with current stock |

**PIC**: everything above, plus `/low`, `/stock <item>` (with recent
history), `/digest`, `/additem`, `/setthreshold`, `/adduser` and
`/count <item> <actual_qty>` (a stock-take correction, recorded as a ledger
adjustment).

**Automatic behaviour:**
- **Low-stock alerts:** one per low-stock episode. The alert re-arms when
  stock recovers, and repeats every 4 hours while stock stays low.
- **Escalation:** damage/missing reports repeat every 30 minutes until the
  PIC taps ✅ Acknowledge (at most 3 reminders).
- **Daily digest** for the PIC.
- **Confirm before write:** every command that changes data asks
  ✅ Yes / ❌ No first.
- **Forgiving item lookup:** exact code → case/underscore-insensitive →
  fuzzy match, with a picker when several items match. The guided flow
  also accepts natural-language search with per-item aliases ("6mm end
  mill").

## Architecture

One async Python process runs both the bot and a 60-second evaluator. They
share a single PostgreSQL connection pool.

```mermaid
flowchart LR
    W[Workers and PIC<br/>Telegram app] <--> T[Telegram Bot API]
    T <-- long polling --> B

    subgraph P[One Python process - asyncio]
        B[Bot handlers<br/>registration gate, commands,<br/>guided flows, confirm buttons]
        E[Evaluator, every 60s<br/>low-stock, escalation, digest]
    end

    B --> DB[(PostgreSQL<br/>append-only ledger<br/>+ stock trigger)]
    E --> DB
    E -- alerts --> T
```

- **python-telegram-bot v22** (fully async), **psycopg 3** async with a
  single shared `AsyncConnectionPool`, and **plain SQL**: no ORM.
- **APScheduler** (through PTB's JobQueue) runs the evaluator on the same
  event loop.
- **Postgres does the integrity work:** a trigger keeps stock in sync with
  the ledger, and constraints enforce the business rules.

## Design decisions worth a look

**An append-only ledger, with stock derived by a trigger.** Every stock
movement is an `INSERT` into `transactions`, and rows are never updated or
deleted. An `AFTER INSERT` trigger applies a signed delta to
`items.current_qty`.
- **Why a delta, not a recomputed sum:** re-summing the ledger inside the
  trigger loses concurrent writes under `READ COMMITTED`.
- **No shortcuts:** a second trigger rejects any direct write to
  `current_qty`.
- **Result:** stock can't drift from its audit trail
  ([`schema.sql`](schema.sql), [`docs/data-model.md`](docs/data-model.md)).

**Negative stock is allowed on purpose.** A `/use` that exceeds recorded
stock gets a warning and a Yes/No confirm, but it isn't blocked. A negative
balance is a signal that something wasn't logged; refusing the entry would
just push people back to paper.

**Confirm-before-write goes through a single write path.**
- **Staging:** commands stage a `pending_actions` row, then an inline
  Yes/No confirms it.
- **One claim, one write:** the claim is an atomic `DELETE … RETURNING`,
  so a double-tap or a redelivered update applies the action once.
- **No stale buttons:** buttons are matched to the exact message they sit
  on, so an old button can't confirm a newer action.
- **Guided flows reuse it:** the tap-driven flows hand off to the same
  mechanism instead of writing on their own.

**Idempotent, at-least-once alerts.**
- **Keys:** every notification carries an idempotency key, built from the
  transaction id for reports and from the alert claim for low-stock. It's
  never built from the date, since two reports on one day would collide.
- **Order:** the low-stock claim and its alert row commit in one
  transaction, and the Telegram message is sent only after commit.

**Rules live in the schema, not in convention.**
- **One active PIC:** a partial unique index enforces it.
- **Positive quantities:** a `CHECK` enforces `qty > 0`, and the direction
  comes from the transaction type.
- **Access control:** a single registration gate runs before every handler.

**Security basics.**
- **Secrets:** they come only from environment variables.
- **Token hygiene:** the bot token is deliberately kept out of logs.
- **Production database:** it uses peer authentication and has no password
  at all.
- **Admin login:** the laptop admin role reaches the database over an SSH
  tunnel. Its grants make ledger rows read-and-insert only, even for the
  admin.

## Testing

357 tests run against a **real PostgreSQL** database, not mocks:
- The schema is built once per session from `schema.sql`.
- Each test runs inside a transaction that's rolled back at teardown.
- So triggers, constraints and concurrency-sensitive SQL are exercised for
  real.

Async handlers are tested with pytest-asyncio.

```bash
uv run pytest        # requires TEST_DATABASE_URL (a disposable database); DB tests skip without it
```

## Running it locally

Prerequisites: Python 3.12, [uv](https://docs.astral.sh/uv/), PostgreSQL,
and a bot token from [@BotFather](https://t.me/BotFather).

```bash
uv sync
createdb stockping
psql -d stockping -f schema.sql      # dev only: it drops and recreates every table
cp .env.example .env                 # set TELEGRAM_BOT_TOKEN, DATABASE_URL, SITE_TZ
uv run python -m stockping
```

Register yourself as the first PIC:
1. Send `/start` to your bot. The reply shows your Telegram ID.
2. Run:
   ```bash
   psql -d stockping -c "INSERT INTO workers (telegram_id, name, role) VALUES (<your_id>, 'Your Name', 'pic')"
   ```

Everyone after that is added from Telegram with `/adduser`.

## Deployment

Production runs **24/7 for $0/month** on an Oracle Cloud Always Free VM,
with the bot and Postgres on the same box.
- **Always on:** a systemd service with `Restart=always`, with the start
  limit disabled so a long outage can't leave it permanently down.
- **Setup:** an idempotent setup script.
- **Updates:** an update script that refuses to deploy schema changes
  until they've been migrated by hand.
- **Backups:** daily `pg_dump` backups.
- **Monitoring:** a healthchecks.io dead-man's switch, which also catches
  the whole VM going down.
- **No open ports:** long polling means nothing inbound is needed except
  SSH.

- [`docs/deployment.md`](docs/deployment.md): first-time setup runbook
- [`docs/operations.md`](docs/operations.md): run, debug, back up, restore, tear down
- [`docs/Deployment_plan.md`](docs/Deployment_plan.md): hosting options and why this one

## Project structure

```
src/stockping/
├── __main__.py        # builds the Application, wires handlers + evaluator
├── config.py          # env-var config
├── db.py              # the shared async connection pool
├── evaluator.py       # 60s tick: low-stock, escalation, daily digest
├── workers.py, items.py, transactions.py, alert_events.py, ...
│                      # one query module per table, plain SQL
└── handlers/          # Telegram handlers: basic, ledger, reports, pic,
                       # catalog, confirm, guided (/menu), alerts, keyboards
tests/                 # 357 tests against real Postgres
schema.sql             # single source of truth for the schema, triggers, constraints
deploy/                # setup/update/backup/heartbeat scripts + systemd units
docs/                  # PRD, bot spec, data model, architecture, audits, runbooks
```

## How it was built

StockPing was built in nine milestones, each against written specs:
- [product requirements](docs/prd.md)
- [bot behaviour](docs/bot-spec.md)
- [data model](docs/data-model.md)
- [architecture](docs/architecture.md)

After milestone 8, a full code audit ([`docs/audit-mile8.md`](docs/audit-mile8.md))
drove milestone 9's fixes. [`docs/audit-mile9.md`](docs/audit-mile9.md)
re-audits the result. Open design questions are tracked in
[`KIV.md`](KIV.md).

## Roadmap

- **Unlisted-item reports:** report damage or loss for things not in the
  catalog without polluting it. The design is written up in `KIV.md`.
- **Item retirement from the bot:** soft-delete as a command.
- **A web dashboard for the PIC** (v2).
- **Natural-language logging** ("used 2 of the 6mm end mills"), post-v1.

## License

[MIT](LICENSE)

