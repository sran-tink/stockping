# Milestone 1 Progress Report — Bot Skeleton

Milestone, per `CLAUDE.md` and `docs/prd.md` §7: **"Bot skeleton: /start, /help, worker registration table wired to Postgres."**

Short version: the code is written and matches every relevant instruction in `CLAUDE.md` and `docs/`. It has **not** been proven to actually work — no real Postgres and no real Telegram connection have ever been reached from this sandbox. Below is the honest split between the two, plus a full instruction-by-instruction check.

---

## 1. What was actually verified (ran, and passed)

| Check | Command | Result |
|---|---|---|
| All modules import | `uv run python -c "import stockping; ..."` | Clean — no syntax/import errors |
| `build_application()` constructs without touching the network | `uv run python -c "..."` with a fake token, no real Postgres | Succeeded: gate registered in group `-1` (1 handler), `/start`+`/help` in group `0` (2 handlers), `post_init`/`post_shutdown` attached, pool present in `bot_data` |
| Pure-logic unit tests | `uv run pytest` | 4 passed — `build_start_reply`, `build_help_text` behavior (reply wording, role-awareness) |
| Fail-fast on missing config | `uv run python -m stockping` with no env vars | Raised `ConfigError: Missing required environment variable: TELEGRAM_BOT_TOKEN` immediately, before touching Telegram or Postgres |
| No forbidden pattern in the codebase | `grep -rn "to_thread\|psycopg.connect("` | Zero matches outside a docstring — confirms async-only DB access, no sync psycopg, no thread-wrapping |

That last `build_application()` check was added *after* the first summary of this milestone, in response to being asked whether things were actually verified — it wasn't part of my original verification pass, and it caught nothing wrong, but it closes a real gap: until this check ran, `build_application()` itself — the function that actually wires the token, the handlers, and the hooks together — had never once been executed, only imported.

---

## 2. What was NOT verified — the real gap

**No live Postgres has ever been reached.**
- `schema.sql` has never been executed by any SQL engine. Not `psql`, not a linter, nothing. Its syntax is correct by careful authoring and cross-checking against `docs/data-model.md`, not by having been run.
- `workers.py`'s query, the `apply_stock_delta()` / `guard_current_qty_write` triggers, the `AsyncConnectionPool` in `db.py` — none of this has ever opened a real connection or touched a real row.
- The 3 tests that would prove the DB wiring works (`tests/test_workers.py`) **skipped**, every time. A skip is not a pass — it means that code path has literally never executed, not even once, in this environment.
- `tests/conftest.py`'s rollback-per-test fixture — the mechanism `CLAUDE.md`'s Testing section commits to — has itself never been exercised. It's plausible psycopg3 code, not proven psycopg3 code.

**No live Telegram connection has ever been reached.**
- This wasn't called out clearly enough in the original summary. `run_polling()` — the call that actually starts long-polling `getUpdates` against Telegram's servers — has never been invoked. Only `build_application()` (construction, no network) has been.
- No real `Update` object from Telegram has ever reached `registration_gate`, `start`, or `help_command`. The command-parsing logic in `_command_name()` (reading `message.entities` for a `BOT_COMMAND` entity) is written against my understanding of the `python-telegram-bot` v22 API, cross-checked against `telegram.constants.MessageEntityType`, but never fired against an actual incoming message.
- I have no real Telegram bot token to test with, so this can't be closed from this sandbox even if Postgres becomes available.

**No test exists for the handler functions themselves.** *(Closed — see update below.)*
- ~~This is a gap distinct from "no live DB/Telegram." `tests/test_basic_handlers.py` only tests `build_start_reply()` and `build_help_text()` — plain functions that take values in and return a string, with no `Update`/`Context` involved.~~
- ~~The actual async handlers — `registration_gate`, `start`, `help_command` — that touch `context.bot_data["pool"]`, `context.user_data`, and `update.effective_message.reply_text()` have no test coverage at all, not even with mocked `Update`/`Context` objects. Nothing has exercised the gate's actual stop-propagation behavior (`ApplicationHandlerStop`), the group-ordering assumption (`-1` runs before `0`), or the `PUBLIC_COMMANDS` allowlist logic end-to-end.~~

**Update:** `tests/test_registration_gate.py` (10 tests, all passing) now exercises the three async handlers directly, with mocked `Update`/`Context` and `get_worker_by_telegram_id` patched out — no live DB, no live Telegram, but real execution of the handler code paths that were previously untested:
- the gate letting an unregistered sender through to `/start` and `/help` but not other commands (`ApplicationHandlerStop` raised, correct reply text, `telegram_id` included)
- the gate passing a registered worker through untouched, and stashing the result in `context.user_data["worker"]`
- the gate no-op'ing on plain text (still looks the sender up once, never replies) and on updates with no `effective_user`
- `start` and `help_command` reading `context.user_data["worker"]` correctly, including the role-aware `/help` text and the unregistered-sender ID inclusion

This closes the handler-coverage gap specifically. It does **not** touch the other two gaps below — these tests patch `get_worker_by_telegram_id` out entirely, so they prove nothing about whether that function works against a real `workers` table, and they never construct a real `python-telegram-bot` `Update` or call `run_polling()`.

**Net effect:** "worker registration table wired to Postgres" is true as *code that expresses the wiring*, not yet true as *proven behavior*. I should not have folded those together into "milestone 1 done" without being explicit about which half was which — the previous summary did flag "no local Postgres" as a caveat, but underweighted it; it read as a footnote on a finished milestone rather than as an open half of it.

---

## 3. Instruction-by-instruction compliance check

### `CLAUDE.md` — Stack
| Instruction | Status |
|---|---|
| Python 3.12 (uv-managed) | ✅ `requires-python = ">=3.12"`, `.python-version` pins 3.12, uv resolved 3.12.14 |
| python-telegram-bot v20+ | ✅ installed 22.8 |
| PostgreSQL (psycopg 3, async) + shared `AsyncConnectionPool` | ✅ written in `db.py`; ⚠️ never opened against a real server |
| APScheduler for the evaluator | Not touched — correct, that's milestone 4 |
| uv project mode | ✅ `pyproject.toml` + `uv.lock` present |
| Read all four docs before writing code | ✅ re-read in full multiple times this session |

### `CLAUDE.md` — Commands
| Instruction | Status |
|---|---|
| `uv add` / `uv run pytest` / `uv run python -m stockping` all work | ✅ all three run without a tooling error (pytest passes what it can; running the bot fails at config-loading, which is correct behavior, not a tooling failure) |
| `psql -d stockping -f schema.sql` initializes the DB | ⚠️ **Never run.** No `psql` in this environment. |
| Never bare `pip install` | ✅ every install went through `uv add` |

### `CLAUDE.md` — Project Layout
✅ Matches exactly what's on disk: `config.py`, `db.py`, `workers.py`, `handlers/basic.py`, `__main__.py`, `tests/`. One repo module per table, as documented.

### `CLAUDE.md` — Architecture
| Instruction | Status |
|---|---|
| One process, one event loop | ✅ by construction (`post_init`/`post_shutdown` hooks run inside `run_polling()`'s loop) — ⚠️ never actually run long enough to confirm there's no loop conflict in practice |
| Evaluator every 60s | N/A — milestone 4 |

### `CLAUDE.md` — Hard Constraints
Every constraint here (append-only ledger, delta trigger not re-SUM, qty always positive, negative stock allowed, idempotency key format, no date-keying) governs `transactions`, `alert_events`, and the trigger logic. **None of this is exercised by milestone-1 code** — milestone 1 only touches `workers`. They're correctly implemented in `schema.sql` (per the docs) but nothing in milestone 1 tests or exercises them.

The one constraint that *does* apply now — **"All secrets come from environment variables, never hardcoded"** — is followed: `config.py` reads `TELEGRAM_BOT_TOKEN`, `DATABASE_URL`, `SITE_TZ` from `os.environ` exclusively, nothing hardcoded anywhere in the codebase.

### `CLAUDE.md` — Database
| Instruction | Status |
|---|---|
| Schema from `schema.sql`, no migration tool | ✅ written this way; ⚠️ never run |
| Tables match the documented six | ✅ by inspection, cross-checked line-by-line against `data-model.md` — not DB-verified |
| DB access via one shared pool, `async with pool.connection()`, never sync/thread-wrapped | ✅ confirmed by grep, see §1 |
| KIV.md pointer | ✅ present |

### `CLAUDE.md` — Gotchas
| Instruction | Status |
|---|---|
| Handlers are `async def` | ✅ all of them |
| No `asyncio.to_thread()` for DB | ✅ confirmed by grep |
| Only one process calls `getUpdates` | Not violated — but also not meaningfully tested, since no process has called `getUpdates` at all yet |
| Shared item resolver, not per-handler | N/A — no item-taking command exists yet (milestone 2+) |

### `CLAUDE.md` — Testing
"Tests run against a real Postgres database built from `schema.sql`... each test runs inside a transaction that's rolled back at teardown."
**Written to spec, not demonstrated.** The fixture exists and is designed correctly on paper, but since it has never run against a real database, I can't claim it satisfies this instruction yet — only that it's built to.

### `docs/bot-spec.md`
| Instruction | Status |
|---|---|
| §2 `/start` — registered: greeting+role; unregistered: not-registered message + `telegram_id` | ✅ implemented in `build_start_reply()`, unit-tested |
| §2 `/help` — full reference split by role | ✅ implemented in `build_help_text()`, unit-tested; scoped honestly to only the commands that exist so far, with a note that more land later |
| §7 "single TypeHandler/filter... one gate, not per-command" | ✅ implemented as `registration_gate` in handler group `-1`; ⚠️ never fired against a real `Update` |
| §7 "every handler logs telegram_id, command, resolved item, result" | ✅ `logger.info(...)` calls present in `start`, `help_command`, and the gate's rejection path; ⚠️ never actually produced a log line, since nothing has run end-to-end |

### `docs/data-model.md` / `docs/architecture.md`
Not applicable to milestone 1's code (they govern the ledger/evaluator, which milestone 1 doesn't touch) — but `schema.sql` was built to match them exactly, checked line-by-line, not DB-verified.

### `KIV.md`
Item #3's minimum fix (telegram_id in the not-registered reply) was applied and both `bot-spec.md` and `KIV.md` were updated to reflect it, with the remainder of that item (`/adduser`) correctly left open for milestone 5.

---

## 4. Bottom line

**Followed:** every applicable instruction in `CLAUDE.md` and `docs/` was followed in how the code is written — env-var-only config, async-only DB access, the single registration gate, the documented project layout, the schema matching the data model exactly, logging in every handler, the KIV update.

**Not yet true:** the milestone's own success condition — "wired to Postgres" — is unproven. Nothing in this codebase has ever touched a real database or a real Telegram server. The handler functions that do the actual work have zero test coverage of their own; only the plain-value helper functions underneath them do.

**To actually close milestone 1**, in order of what would catch the most:
1. Get a real Postgres reachable (local install, Docker, or a cloud free tier) and run `schema.sql` against it for real.
2. Run `uv run pytest` with `TEST_DATABASE_URL` set and confirm the 3 currently-skipped tests actually pass, not just stop skipping.
3. ~~Add tests for `registration_gate`, `start`, and `help_command` themselves...~~ **Done** — `tests/test_registration_gate.py`, 10 passing tests, see the update above.
4. Get a real bot token from BotFather and run `uv run python -m stockping` against real Telegram, at least once, to confirm `run_polling()` and the full round trip actually work.

Remaining: #1, #2, and #4 — all three require a live Postgres and/or a live Telegram bot token, neither of which exists in this sandbox.
