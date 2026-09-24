# StockPing — Architecture Overview (Rev 3.0)

## 1. System Summary

One Python process, one database, one interface (Telegram). Everything else was deliberately cut for v1.

```
                    ┌─────────────────────────────────────┐
 Workers' phones ──▶│        StockPing process            │
 (Telegram)         │                                     │
                    │  Bot handlers ──┐   Evaluator task  │        PIC's phone
 PIC's phone  ◀────│  (long polling) │   (every 60 s)    │───▶    (Telegram DMs)
 (acknowledge)      │                ▼                   │
                    │         PostgreSQL                 │
                    │         (on same host)             │
                    └─────────────────────────────────────┘
```

- **Bot handlers** — long-poll the Telegram API for messages, validate sender and input, write ledger rows, reply to workers, and immediately DM the PIC for requests/damage/missing.
- **Evaluator** — a scheduled task (every 60 s) that finds items below threshold, applies cooldown and idempotency, DMs the PIC low-stock alerts, and re-notifies unacknowledged damage/missing reports every 30 min (max 3 escalations).
- **PostgreSQL** — sole source of truth. Holds workers, items, the append-only transaction ledger, alert events, and per-item alert state.

## 2. Technology Stack

| Layer | Choice | Rationale |
|---|---|---|
| Language | Python 3.12 (uv-managed) | Strongest language of the solo builder; app is small enough that language choice has no performance impact |
| Bot framework | python-telegram-bot v20+ | Mature async Telegram library; long polling built in |
| Database | PostgreSQL 16 | Concurrency-safe, robust, and a job-market-relevant skill |
| DB access | psycopg 3, async, plain SQL | No ORM — the schema is small and fixed; SQL is explicit and reviewable. One `psycopg_pool.AsyncConnectionPool`, shared by bot handlers and the evaluator — no `asyncio.to_thread()` wrapping sync psycopg, so there's exactly one DB-access style in the codebase |
| Scheduler | APScheduler | Runs the evaluator inside the same process/event loop |
| Schema management | schema.sql executed via psql | No migration tooling for v1's fixed schema; revisit if schema evolves |
| Environment | uv (project mode) | Deterministic installs from uv.lock; same tool on dev machine and VM |
| Hosting | Oracle Cloud Always Free VM (dev → deploy) | Permanent free tier; one VM runs process + Postgres |
| Process supervision | systemd | Auto-start on boot, auto-restart on crash |

## 3. Key Design Decisions

1. **Ledger-first writes.** Every stock change is an INSERT into `transactions` before anything else happens. Stock can always be rebuilt by summing the ledger; nothing is lost if the process dies mid-operation.
2. **Derived stock via database trigger.** `current_qty` is never written by application code. An AFTER INSERT trigger on `transactions` applies the new row's delta. This guarantees consistency regardless of which code path inserts a transaction, and stays correct when two workers log against the same item concurrently — a full re-SUM would not, under READ COMMITTED. The ledger remains the authority: stock can always be rebuilt by summing it, and the tests assert exactly that.
3. **One process, one event loop.** Bot polling, evaluator, and notifications share a single asyncio loop. python-telegram-bot v20 and APScheduler (AsyncIOScheduler) are both async-native, so no threads or second process needed at this scale. DB access follows the same rule: async psycopg through one shared `psycopg_pool.AsyncConnectionPool`, not sync psycopg behind `asyncio.to_thread()` — no thread pool needed for the database either.
4. **Long polling, not webhooks.** No public URL, no TLS certificate, no inbound ports. Works identically on a laptop and a VM. Trade-off: requires an always-on process (acceptable — the VM runs 24/7 anyway). Webhooks are the documented v3 upgrade if scale ever demands serverless.
5. **Two alert paths.** Reported events (damage, missing, request) notify the PIC immediately in the bot handler, keyed for idempotency on the transaction id. Derived conditions (low stock) go through the 60-second evaluator, which alerts once per low-stock episode (re-armed when stock recovers) with a 4-hour re-alert while it stays low. The same evaluator tick also re-checks unacknowledged damage/missing alerts and escalates every 30 min (max 3), and pushes `/digest` once a day at 07:00 `SITE_TZ` (`digest_state` tracks whether today's has gone out) — one scheduled job total, not two, three, or four.
6. **State that must survive a crash lives in Postgres, not memory.** The confirm-before-write flow every DB-affecting command goes through (bot-spec.md §4a) and alert acknowledgment are the two places outside the ledger that need multi-message state; both are modeled as ordinary rows (`pending_actions`, `alert_events` — acknowledged by id through an `ack:<id>` button) instead of `ConversationHandler`'s in-process state, so a restart mid-exchange loses nothing that matters — this is also why the inline Yes/No/pick buttons are a plain `CallbackQueryHandler` keyed off a Postgres row rather than a stateful conversation.

## 4. Failure Modes

| Failure | Behavior | Mitigation |
|---|---|---|
| Telegram API unreachable | Polling retries with backoff; bot unresponsive | systemd restart; messages queue at Telegram and arrive on reconnect |
| Postgres down | Commands fail with friendly error; no writes lost (ledger is transactional) | systemd restarts Postgres; process reconnects |
| Process crash mid-command | Ledger insert is a single transaction — either committed or not, never partial | Append-only ledger makes recovery trivial; no partial state possible |
| Evaluator down | Low-stock alerts delayed, everything else works | Same process as bot — if it's down, everything restarts together |
| Duplicate Telegram updates | Ledger may receive duplicate rows on Telegram retry | Harmless for stock totals; dedupe of *notifications* handled by idempotency keys |

## 5. Growth Path

- **v2 — Dashboard:** SvelteKit frontend + small API layer (FastAPI) reading the same Postgres tables. Nothing in v1 changes; the dashboard is purely additive.
- **Post-v1 — LLM parsing:** natural-language logging ("used 2 bottles of cutting oil") parsed to structured transactions inside the bot handler, then passed through the same validation + ledger path. The LLM is a parser, not an actor — the database trigger still guarantees stock correctness.
- **v3 — Webhooks:** swap long polling for Telegram webhooks if the bot moves to serverless hosting.