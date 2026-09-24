# StockPing — Code Audit (milestone 9 re-audit)
    
**Scope:** branch `mile-9-corrections`: the milestone-8 codebase (commit `8d45108`, audited in `docs/audit-mile8.md`) plus the fixes for C1–C5. This file supersedes `audit-mile8.md`. Findings that were fixed are kept below, marked **✅ Fixed in milestone 9**, so the history stays readable.
**Method:** full read-through, plus `uv run pytest` against the disposable test DB (**355 passed** after the fixes; 345 before. Checked in both directions: 17 of the new/updated tests fail against the milestone-8 `src/`), plus small runtime checks against the installed library versions (python-telegram-bot 22.8, httpx 0.28.1) wherever a finding depended on library behaviour.
**Yardstick:** 25 people in one CNC/tooling shop, at most ~10 using it at once, a few hundred items, one PIC. Findings that only matter at a scale this bot will never reach are left out on purpose.
**Companion:** `docs/ARCHITECTURE_audited.md` is the standalone system map (updated for milestone 9).

---

## 0. What changed in milestone 9

| Finding | Fix | Where | New/updated tests |
|---|---|---|---|
| **C1** reply to the original alert stops working after a reminder | Damage/missing DMs **and every reminder** now carry an **✅ Acknowledge** button (`ack:<alert_event_id>`). `acknowledge_alert_event` now matches `WHERE id = %s`, never a Telegram message id. Reply-to acknowledgement is removed. | `handlers/keyboards.py` (`build_ack_keyboard`), `handlers/reports.py` (`_notify_pic`), `evaluator.py` (`run_escalation_check`), `alert_events.py` (`acknowledge_alert_event`), `handlers/alerts.py` (`ack_callback`), `__main__.py` | `test_alert_events.py::test_acknowledge_still_works_after_an_escalation_replaced_the_message_id`, reminder-button assertion in `test_evaluator.py`, ack-button assertion in `test_reports_async_handlers.py` |
| **C2** anyone could acknowledge, in any chat | `ack_callback` requires `worker.role == "pic"`. Unregistered senders are still stopped earlier by `registration_gate`'s callback branch. Keying on the alert id makes chat scoping irrelevant. | `handlers/alerts.py` | `test_alerts_async_handlers.py` (non-PIC, unregistered, already-acked, double-tap, DB error, "a reply no longer acknowledges") |
| **C3** guided "no results" buttons always said "expired" | The no-results message's id is stored as `prompt_message_id`. | `handlers/guided.py` (`guided_text_reply`, search step) | `test_guided.py::…no_results_offers_search_again` (asserts the stamp with the *new* id), `…no_results_buttons_are_accepted_after_the_new_message_is_stamped` (text step → Cancel tap, in-memory row) |
| **C4** double-tap Yes overwrote the success text with "expired" | A claim miss answers with a **toast only** and never edits the message. | `handlers/confirm.py` (`confirm_callback`) | `test_confirm.py::…shows_expired_as_a_toast_only`, `…double_tapped_yes_applies_once_and_keeps_the_success_message` |
| **C5** low-stock claim and alert row were separate autocommit statements | Re-arm, claim and `alert_events` inserts now run in one explicit `conn.transaction()`. DMs are sent after the commit. The `insert_transaction` docstring was corrected. | `evaluator.py` (`run_low_stock_check`), `transactions.py` | `test_evaluator.py::…rolls_back_the_claim_if_the_alert_row_fails` (real Postgres), `…send_failure_keeps_the_alert_row` |

Spec updates made in the same change, so docs and code agree: `docs/bot-spec.md` §4 (acknowledgement is a PIC-only button on the alert and on every reminder) and §7 (the plain-text precedence loses its old rule 1 and is now guided → Y/N → ignore); `docs/data-model.md` (`telegram_message_id` is informational; the claim transaction is explicit); `docs/architecture.md` §3.6.

Not in scope for this branch and still open: C6–C11, S1, S5, S8, S10, and all of §4/§5 (see §6).

---

## 1. Architecture summary

One Python process runs python-telegram-bot's long-polling loop and a 60-second JobQueue "evaluator". Both share one autocommit `psycopg_pool.AsyncConnectionPool` against a local Postgres.

- **Write path.** Handler parses → `resolve_item` → stage a row in `pending_actions` (one row per user, 2-minute TTL, tied to the id of the prompt message) → inline ✅/❌ → `confirm_callback` atomically claims the row with `DELETE … RETURNING` → `apply_*` → `INSERT INTO transactions` → the `apply_stock_delta` trigger adjusts `items.current_qty`.
- **Reported events** (damage, missing, request). The PIC gets a DM right after the ledger insert. The DM is keyed by `<type>:<transaction_id>` in `alert_events`.
- **Derived events.** The evaluator claims low-stock episodes with an atomic arm/disarm `UPDATE … RETURNING`. It also re-sends unacknowledged damage/missing alerts (30 min apart, max 3) and pushes a daily 07:00 digest.
- **Guided flows** (`/menu`, or a bare `/use` etc.) are button-driven state machines stored in the same `pending_actions` row. They always end in the same confirm step, so every action type has exactly one write path.

The core design is sound and above what this size of project usually gets: an append-only ledger, a delta trigger, a guard trigger that blocks direct `current_qty` writes, idempotency keys per logical event, atomic claims, and crash-surviving state in Postgres rather than in memory. Most of the problems below are at the **edges**: alert acknowledgement, the guided flow's UX paths, transaction boundaries, logging, and repository hygiene. After milestone 9, the acknowledgement, double-tap, guided-no-results and claim-transaction issues are fixed. What remains open is logging (S1), delivery honesty and retries (C6), input edges (C7, C8, C10), and repo hygiene (§5).

---

## 2. Correctness

Severity reflects likelihood **in this workshop**, not in the abstract.

### C1. Replying to the original alert stops working after the first reminder — **High** — ✅ Fixed in milestone 9
> **Fix:** acknowledgement is now an `ack:<alert_event_id>` button on the alert and on every reminder, matched by alert id (§0). The overwrite of `telegram_message_id` in `record_escalation` is still there and is now harmless, because nothing matches on it.

- `alert_events.py:119-126`: `record_escalation` overwrites `telegram_message_id` with the reminder's message id.
- `alert_events.py:159-164`: `acknowledge_alert_event` matches only the *current* `telegram_message_id`.
- Scenario: a worker reports a damaged caliper. 30 minutes later the PIC gets "🔁 Reminder (1/3)", scrolls up, and replies "ok" to the **original** alert, which is the natural thing to do. No row matches, so the reply falls through `plain_text_reply` and is **silently ignored** (no bot reply at all). Reminders 2 and 3 still fire, and the report ends up in the digest as "unacknowledged after max escalations". The PIC concludes the bot is broken.
- No test covers "acknowledge after an escalation". `test_alert_events.py:135` actually asserts the overwrite.

### C2. Acknowledgement is not tied to the PIC or the chat — **Medium** — ✅ Fixed in milestone 9
> **Fix:** `ack_callback` rejects anyone who isn't the PIC. The alert id in the button's data makes chat scoping irrelevant. Plain-text replies no longer reach `alert_events` at all.

- `alerts.py:29-51`: `_try_acknowledge` runs for **any** sender, including unregistered ones. `registration_gate` lets all plain text through (`basic.py:75-78`), and `_try_acknowledge` never looks at `context.user_data["worker"]`.
- Telegram `message_id` is unique **per chat**, not globally. A worker replying to any bot message in *their own* chat sends that chat's message id. If it happens to equal the id of an open alert in the PIC's chat, that alert is marked acknowledged and the worker is told "✅ Acknowledged."
- Accidental collisions are unlikely because each user's ids come from a separate counter. But the lookup has no correct scoping at all, and the fix is one line.

### C3. Guided search "no results": both buttons always say "expired" — **High (UX, main worker path)** — ✅ Fixed in milestone 9
> **Fix:** the no-results message is stored as the row's `prompt_message_id`. A new test drives text step → Cancel tap across both handlers, instead of relying on coinciding mock ids.

- `guided.py:543-545`: on zero hits the bot sends a **new** message with `[🔎 Search Again] [❌ Cancel]`, but never stores that message's id as `prompt_message_id`.
- `guided.py:402`: every guided button requires `query.message.message_id == pending.prompt_message_id`. Tapping either button on the no-results message therefore always shows "This step has expired… Start again with /menu".
- Free-text search failing is the *most common* guided failure (typos, local names), so this lands on workers regularly. The test `test_guided.py:283` passes only because the mock's default message id (555) matches the pending row's default id. The mock hides the bug.
- (The `search:again` branch at `guided.py:417-419` also only edits text. The step is still `search`, so typing a new query works, but the button text suggests otherwise.)

### C4. A fast double-tap on ✅ Yes replaces the success message with "expired" — **Medium** — ✅ Fixed in milestone 9
> **Fix:** a claim miss answers with a toast (`query.answer(EXPIRED_TEXT)`) and leaves the message alone. A genuinely expired prompt keeps its (now inert) buttons; tapping them only gives the toast.

- `confirm.py:191-195`: when the claim finds no row, the handler **edits the message** to "This confirmation has expired or was already used."
- Scenario: a worker double-taps Yes, which gloved hands and a slow shop Wi-Fi make likely. Updates are processed in order: tap 1 applies and edits the message to "✅ Recorded…"; tap 2 then claims nothing and **overwrites** it with "expired or already used". The worker sees what looks like a failure, re-enters the `/use`, and the ledger now has a **duplicate** usage. The atomic claim correctly blocks the double write, but the UX pushes the user into making one by hand.

### C5. Low-stock claim and alert row are not one transaction, despite the docs — **Medium** — ✅ Fixed in milestone 9
> **Fix:** `run_low_stock_check` wraps ensure/re-arm/claim/insert in `conn.transaction()` and sends the DMs after the commit. Verified against real Postgres: a failing insert leaves the item armed and the next tick alerts. Side effects are in §2b (N2, N3). The last bullet below (tests run in a single transaction while production runs in autocommit) is **still true**. The new test works because `conn.transaction()` becomes a savepoint inside the fixture's transaction.

- `db.py:24` sets `autocommit=True`, and no production code opens `conn.transaction()`.
- `evaluator.py:75-90`: `claim_low_stock_alerts` (sets `is_armed=false`) commits, then `insert_alert_event` commits separately, then the DM is sent.
- `docs/data-model.md` §2 says: *"Insert the `alert_events` row in the same transaction as the claim."* If the process dies or the DB call fails between the two, the episode is disarmed with no alert row and no DM. The next alert comes only at the 4-hour re-alert.
- The same doc/code mismatch exists in `transactions.py:58-60` ("run inside the same statement's transaction" covers the INSERT and the trigger, which is true, but the follow-up SELECT is a separate autocommit statement; harmless here).
- Tests hide the difference: `conftest.py:62-73` runs every test inside one transaction, while production runs in autocommit. The tests never exercise the real transaction mode.

### C6. A failed request DM is lost for good, and the worker is told it was sent — **Medium**
- `reports.py:119-134`: `insert_alert_event` commits the idempotency key *before* `send_message`. On `TelegramError` the error is logged and the row is left with `telegram_message_id IS NULL`. Nothing ever retries requests: escalation covers only `damage`/`missing` (`alert_events.py:97`).
- `reports.py:70` and `:86`: the worker always gets "📨 Request sent to PIC" / "PIC notified", even when there is **no active PIC** (`reports.py:113-115`) or the DM failed. `test_reports_async_handlers.py:576-606` asserts this misleading reply.
- `prd.md` §4 promises "at-least-once delivery". For requests it is at-most-once.

### C7. Edited messages re-run handlers — **Low–Medium**
- Verified at runtime: `MessageHandler(filters.TEXT & ~filters.COMMAND)` (`__main__.py:92`) matches an `edited_message` update. For commands, PTB 22.8's `CommandHandler` source sets the default filter to `filters.UpdateType.MESSAGES`, which by definition includes edited messages (checked in the source, not run).
- Effects: editing an old "Y" message applies whatever is currently pending. Editing a message during a guided flow feeds it in as the next step. Editing an old `/use` command re-stages it (harmless, because it still needs a tap).
- `run_polling(allowed_updates=Update.ALL_TYPES)` (`__main__.py:120`) also subscribes to update types the bot never handles.

### C8. Quantity validation doesn't match `NUMERIC(10,2)` — **Low–Medium**
- `common.py:29-39` accepts any finite `Decimal`. The schema (`schema.sql:69`) stores 2 decimal places and `qty > 0`.
- `/use x 0.001` passes `qty > 0` and stages "Use 0.001 …". At apply time Postgres rounds it to `0.00`, the `CHECK (qty > 0)` fails, and the worker sees "⚠️ Couldn't record that — please try again", which will fail again.
- `/use x 1.234` is staged as 1.234 and **silently recorded as 1.23**.
- `/restock x 1e9` overflows → the same misleading "try again".
- The guided qty button parses callback data with a bare `Decimal(parts[2])` (`guided.py:495`), with no positivity check. That only matters for a forged callback, and the DB CHECK is the backstop.

### C9. `/count` reads, computes, then writes without a lock — **Low (latent)**
- `pic.py:612-630`: `SELECT current_qty` → `delta = actual − current` → `INSERT` adjustment. These are separate autocommit statements with no `FOR UPDATE`.
- **In practice this can't happen today.** PTB processes updates one at a time (`max_concurrent_updates=1`, checked in the installed 22.8), and the evaluator never writes to the ledger. So no `/use` can land between the read and the insert. It becomes a live bug as soon as someone enables `concurrent_updates` or runs a second writer (a v2 dashboard, a script). A physical count is the one command where a wrong number defeats the purpose, and the fix is cheap.
- `test_pic_async_handlers.py:652` proves the delta is computed at *apply* time. It does not prove the read and write are atomic.

### C10. Unrecognised text gets no reply at all — **Medium (UX)**
- `alerts.py:54-59` → step 4 "ignore". Cases that hit it:
  - typing `5` at the guided **qty** step (it only accepts buttons until "Other quantity" is tapped; `guided.py:540-581` returns False for `step == "qty"`);
  - typing a new search while the **pick** list is showing;
  - typing `used 2 end mill` with no command;
  - typing anything after the 2-minute TTL expired.
- For a shop-floor user, silence reads as "the bot is down".

### C11. Smaller correctness notes
- **Negative stock:** correct by design. `/use` beyond stock gets the "⚠️ Only N left…" prompt (`ledger.py:63-70`) and the balance may go negative. This matches the hard constraint. ✔
- **Concurrent restocks / concurrent uses:** correct. The delta trigger (`schema.sql:166-176`) re-reads the row after taking the row lock, so concurrent inserts serialise. ✔ But this headline claim **has no concurrency test**. `test_item_alert_state.py:165` ("is_atomic_and_never_double_claims") calls the claim twice *sequentially* on one connection, which proves idempotence, not atomicity.
- **Stale buttons:** handled well by matching `prompt_message_id` (`pending_actions.py:113-123`), with a regression test (`test_pending_actions.py:110`). ✔
- **Double apply:** impossible, because `DELETE … RETURNING` is the claim. ✔
- `confirmation_reply` peeks and then claims (`confirm.py:237-241`) as two statements. With sequential update processing no other update can run between them. Not a live issue.
- The guard trigger covers `UPDATE` only. An `INSERT INTO items (…, current_qty)` with a non-zero value is accepted with no ledger backing (the test fixtures rely on this). `insert_item` never does it. Low.
- There is no `application.add_error_handler`. Exceptions outside the try-blocks (`guided.py:166-182` low/digest, the pool acquire at `confirm.py:169`) leave the button spinning with no user feedback.
- ~~Low-stock alerts can also be "acknowledged" by reply.~~ Gone in milestone 9: only damage/missing alerts carry the ack button.

### 2b. New observations from the milestone-9 re-audit

These come from re-reading the changed code paths. None are regressions in stock correctness.

- **N1. Alerts sent before this deploy can't be acknowledged by button — Low, transitional.** Their DMs were sent without a keyboard, and reply-to acknowledgement is gone. They still escalate, and **each reminder carries the button**, so the PIC can acknowledge from reminder 1 onward. Anything already at 3/3 stays in the digest's "unacknowledged" list. To clear old ones at deploy time: `UPDATE alert_events SET acknowledged_at = now() WHERE type IN ('damage','missing') AND acknowledged_at IS NULL AND created_at < '<deploy time>';` (a one-off; `alert_events` isn't the ledger).
- **N2. An exception in the low-stock transaction now skips the rest of that tick — Low.** Previously each claim's insert had its own `try/except`. Now any DB error inside the `conn.transaction()` block propagates to `evaluator_tick`'s outer `except` (`evaluator.py:184-195`), so that tick's escalation check and digest push are skipped. Everything retries 60 s later and nothing is lost. This is the intended trade (atomic claim over a partial tick), but it's a behaviour change worth knowing.
- **N3. A failed low-stock send is still silent until the 4-hour re-alert — Medium, pre-existing (C6 family).** C5 made the claim and the alert row atomic. It doesn't make the *send* reliable: a `TelegramError` after commit leaves `telegram_message_id IS NULL`, and nothing retries it. R5's retry-undelivered query (`telegram_message_id IS NULL AND acknowledged_at IS NULL`) now covers all three alert types cleanly, because every undelivered alert is reliably recorded.
- **N4. A PIC's text reply to an alert now gets silence — Medium, raises C10's priority.** A PIC who replies "ok" out of habit falls through to the plain-text chain and is ignored with no feedback. R9 (reply to unhandled text with a hint) would cover this; a PIC-specific hint could say "Tap ✅ Acknowledge on the alert".
- **N5. Acknowledgement is visible only as a toast — Optional polish.** The alert DM keeps its original text with the button removed, so a PIC scrolling back can't tell at a glance which alerts they acknowledged, or when. Editing the text to append `— ✅ acknowledged 10:32` (site-local) would give a visible trail at no cost.
- **N6. `idx_alert_events_message` is now unused — Optional polish.** Nothing queries `alert_events` by `telegram_message_id` any more. It's harmless at this size. Drop it with the next deliberate schema change, not as a one-off `ALTER`, to avoid more drift between `schema.sql` and the live DB (see `docs/progress.md`).
- **N7. Earlier copies keep their buttons until tapped — By design.** Acknowledging from reminder 2 removes only that message's button. Tapping the button on the original afterwards answers "Already acknowledged." and removes it. Removing every copy's button would mean storing every message id, which isn't worth it.

---

## 3. Security

| # | Finding | Verdict |
|---|---|---|
| S1 | **Bot token is written to the logs.** `__main__.py:114-117` sets the root logger to INFO. httpx (PTB's HTTP client) logs every request at INFO as `HTTP Request: POST https://api.telegram.org/bot<TOKEN>/getUpdates …` (checked in `httpx/_client.py:1740`). PTB never sets the httpx logger's level, so after `basicConfig(INFO)` its effective level is INFO (checked at runtime). Long polling produces that line every few seconds, so the token ends up in stdout/journald and in any log you paste into an issue or a screenshot. Anyone holding the token can impersonate the bot, read its updates, and DM your workers. | **Fix** (1 line) |
| S2 | **SQL injection: none found.** Every value is a bound parameter. The f-strings in SQL only interpolate module constants (`_ITEM_COLUMNS`, `_ALERT_EVENT_COLUMNS`, `CONFIRMATION_TTL`) or *parameter names* generated from a loop index (`items.py:243-245`). User text never reaches SQL as syntax. `LIKE` wildcards in user search text (`%`, `_`) are not escaped, which only broadens a search. | Clean |
| S3 | **Secrets:** token and DB URL come only from env (`config.py:31-37`). `.env` is git-ignored and `.env.example` holds placeholders. No hardcoded secrets anywhere in the tree. | Clean |
| S4 | **PIC-only commands:** every PIC handler checks `worker.role != "pic"` first (`pic.py:277, 296, 326, 349, 393, 443, 505`). Menu callbacks re-check server-side (`guided.py:159-162`). Guided `_finalize` re-checks (`guided.py:340`). The `apply_*` functions do **not** re-check the role, but a pending row can only be claimed by the `telegram_id` that staged it, so a worker cannot reach `apply_adduser`. Acceptable. | OK |
| S5 | **Typed `/restock` is open to every worker; guided restock is PIC-only** (`guided.py:99-107`). This is documented as a trust decision, but the two paths contradict each other. In a tool crib, "anyone can restock any amount" also means anyone can cover a shortfall by typing a restock, and the ledger records it as legitimate supply. Decide one rule. | Decide |
| S6 | **Alert acknowledgement by anyone** (C2). | ✅ Fixed (m9) |
| S7 | **Deactivation takes effect immediately:** the gate re-reads `is_active` on every update (`workers.py:70-86`). ✔ | Good |
| S8 | **Group chats are not excluded.** If the bot is added to a group, commands work there and prompts and replies (stock levels, names) are visible to the group. There is no `filters.ChatType.PRIVATE`. | Polish |
| S9 | **Unregistered users can still cause DB work.** Their plain text runs `_try_acknowledge` (an UPDATE) and the gate's SELECT. Not meaningful at this size; it's listed only because it's the same root cause as S6. | — |
| S10 | `truststore.inject_into_ssl()` (`__main__.py:110`) switches TLS verification to the OS trust store. This is fine on a VM you control. On a dev laptop with antivirus TLS interception it means the bot trusts the interceptor. It's a local workaround shipped as a production default; put it behind an env flag. | Polish |

---

## 4. Overengineering audit

Two bars: **(a)** justified for 25 real users in one workshop? **(b)** justified as hiring signal? ❌❌ = fails both.

| Module / pattern | (a) Real use | (b) Portfolio | Verdict |
|---|---|---|---|
| Append-only ledger + delta trigger + guard trigger (`schema.sql:166-199`) | ✅ An audit trail of who took what is the product. | ✅ The strongest thing in the repo. | **Keep.** |
| Idempotency keys per logical event (`alert_events`) | ✅ Prevents double DMs on retry. | ✅ | Keep. |
| Low-stock arm/re-arm + 4 h re-alert (`item_alert_state`) | ✅ One alert per episode is exactly what a PIC wants. | ✅ | Keep. |
| Confirm-before-write on **every** command (`pending_actions`, `confirm.py`) | ⚠️ Protects against typos, which is good for `/count`, `/adduser` and overshoots. But it adds a tap to the most frequent action (`/use`) and to the end of a guided flow the user already built entirely from buttons. | ✅ Stale-button protection and the atomic claim are good signal. | Keep the mechanism. Consider dropping the extra confirm for guided flows, or making the last guided step the confirm. |
| **Plain-text Y/N fallback** next to buttons (`confirm.py:217-255`, precedence rules in `alerts.py`) | ❌ Inline buttons work on every Telegram client. The fallback exists because `/use` overshoot used Y/N before buttons were added. | ❌ It adds peek-then-claim logic, a precedence chain, and the C7 risk. | **❌❌ Remove.** |
| **Three search implementations** (`resolve_item`, `search_items`, `list_items`) | ❌ With a few hundred items, one ranked search would serve typed, guided and `/list`. | ⚠️ A reviewer will ask why `/use end mill 2` and guided "end mill" find different things. The CLAUDE.md rule "don't merge them" is a process artefact, not a reason. | Consolidate into `search_items` + a thin "exactly one?" wrapper for typed commands. |
| **`items.aliases` column + tier 5 of the CASE** (`schema.sql:42-55`, `items.py:225`) | ❌ Never written by the app, no UI, "PIC adds via SQL later". | ❌ Dead schema; it shows speculative design. | **❌❌ Remove until someone needs it**, or add `/alias <item> <word>`. |
| **Two item pickers** (`pick:<index>` in `confirm.py:119-154` for typed commands, `<flow>:item:<id>` in `guided.py:450-482`) | ❌ Same UI job, two code paths, two payload shapes. | ❌ Duplication. | ❌❌ Merge: the typed ambiguity case can drop into the guided `pick` step. |
| Hybrid typed + guided entry for the same command (`*_command_entry`) | ✅ PIC and power users type; floor workers tap. | ✅ | Keep. |
| `digest_state` singleton table for the 07:00 push | ✅ Survives restarts and retries a failed DM; `job_queue.run_daily` would do neither. | ✅ | Keep. |
| One repo module per table, frozen dataclasses | ✅ Cheap and readable. | ✅ | Keep. (`digest_state.py`, two 3-line queries, is ceremony but harmless.) |
| Pure `build_*`/`parse_*` vs async-handler split | ✅ Makes 200+ fast unit tests possible. | ✅ | Keep. |
| `keyboards.py` split to avoid an import cycle | ✅ | ✅ | Keep. |
| Single-active-PIC partial unique index | ⚠️ It enforces a real v1 assumption, but in a real shop the PIC goes on leave, and then nobody gets alerts. | ✅ A neat constraint. | Keep the index; plan a "backup PIC" (see §8). |
| `_THRESHOLD_INVALID` sentinel, `none/off/-/n/a/na` keywords | ⚠️ Five synonyms for "none" is more than needed. | Neutral | Fine. |
| `clock_timestamp()` vs `now()` reasoning | ✅ It does fix a real key collision. | ✅ It shows you understand Postgres time semantics. | Keep. |
| Docstrings that cite `KIV.md #3`, "milestone 8 Feature 3", "now-settled option b" (throughout) | ❌ They explain the *history of the decision process*, not the code. | ❌ It reads as generated. A reviewer skims past, then distrusts the comments. | ❌❌ Rewrite to explain *why* in present tense and drop the process references. |
| `truststore` as a runtime dependency | ❌ Needed only on one dev laptop. | ❌ | ❌❌ Move behind `STOCKPING_USE_OS_TRUSTSTORE=1`. |

**Blunt summary:** the data layer is right-sized and is the best part of the project. The overengineering is all in the **input layer**. Milestones 7 and 8 were built *on top of* earlier behaviour instead of *replacing* it, so there are now two confirm paths, two pickers, three searches, and a speculative column. Removing the Y/N fallback, one picker, one search and the aliases column would cut roughly 250 lines and several test files, and the bot would behave the same.

---

## 5. Portfolio lens: what a senior reviewer sees

### What they will flag first (in the order they'll see it)
1. **No `README.md`.** The repo opens on a file list. There is nothing that says what this is, a screenshot/GIF of the bot, how to run it, or the key design decisions. For a portfolio piece this is the single biggest gap.
2. **AI scaffolding in the root:** `CLAUDE.md`, `milestone_8.md` (literally the prompt used to build milestone 8), `progress_mile1.md` (an AI self-assessment: "I should not have folded those together…"), and the "Prompt for a Claude Code session" block in `docs/Deployment_plan.md:81-114`. Using AI isn't the problem; *leaving the prompts in* is. It shifts the question from "can this person build" to "can this person explain what was built". Move them to a `dev-notes/` directory or out of the repo.
3. **No CI.** 345 passing tests and nothing runs them on push. A GitHub Actions workflow with a `postgres:16` service container is about 30 lines and turns "has tests" into "tests pass, badge proves it".
4. **The docs contradict each other:** `docs/architecture.md:34` says hosting is Oracle Cloud, `docs/Deployment_plan.md:21-33` recommends GCP. (The `data-model.md` claim/alert transaction mismatch, C5, is fixed in milestone 9, and the specs were updated alongside the acknowledgement change.) Reviewers do check docs against code.
5. **Handlers repeat themselves.** `use_command`, `restock_command`, `request_command`, `report_command` (`ledger.py:80-177`, `reports.py:140-242`) are about 40 near-identical lines each: parse, qty-check, resolve, picker-or-not-found, stage, except. `pic.py` is 634 lines and `guided.py` 585. A reviewer will ask for a `stage_item_command(action_type, build_prompt, extra_payload)` helper.
6. **Loose typing at the core seam:** `apply_*(conn, *, bot, worker, payload: dict)` has untyped `conn` and `bot` and an untyped dict payload. `TransactionType = str  # "use" | …` (`transactions.py:21`) should be a `Literal[...]` or `StrEnum`. There's no ruff or mypy config.
7. **Most handler tests use a mocked pool that yields `None`** (`FakePool` in 7 test files) and monkeypatch every repository call. They're fine as unit tests, but C3 shows mocks hiding a real bug. There's no end-to-end test that drives a handler against the real test DB.

### What will impress them
- **The ledger design, and that you can explain it:** append-only table, delta trigger chosen *because* a `SUM()` recompute loses writes under READ COMMITTED, and a guard trigger using `pg_trigger_depth()` so nothing can bypass it. That's senior-level database reasoning. Lead your README with it.
- **Idempotency keyed per logical event, with the "never key on date" reasoning written down.**
- **Atomic claims everywhere it matters** (`DELETE … RETURNING`, `UPDATE … RETURNING`) plus the stale-button `prompt_message_id` check with a regression test.
- **Real-Postgres tests with per-test rollback**, not SQLite fakes, so triggers and constraints are tested for real.
- **Crash-surviving conversation state in Postgres** instead of `ConversationHandler` memory.
- **Honest scope control:** long polling instead of webhooks, `schema.sql` instead of Alembic, one process, and written reasons for each.
- **Environment-only config**, and fail-fast on missing variables.

### What to prepare to defend in an interview
"Why a trigger and not application code?" · "Why confirm every write?" · "What happens if Telegram redelivers a callback?" · "Why is `current_qty` allowed to go negative?" · "What breaks if you turn on `concurrent_updates`?" (answer: C9, and nothing else, because the claims are atomic). · "Why two search functions?" Have a better answer than "the spec said so", or merge them.

---

## 6. Prioritised fix list

| # | Tag | Item | Ref | Status |
|---|---|---|---|---|
| 1 | [must-fix] | Replace reply-to acknowledgement with an **✅ Acknowledge button** keyed by `alert_event.id` and restricted to the PIC (fixes C1 + C2 together) | C1, C2 | ✅ m9 |
| 2 | [must-fix] | Stop logging the bot token: set the `httpx` logger to WARNING | S1 | open |
| 3 | [must-fix] | Add `README.md` (what/why, screenshot, run steps, ledger design in 5 bullets) | §5.1 | open |
| 4 | [must-fix] | Guided no-results: store the new message id so Search Again / Cancel work | C3 | ✅ m9 |
| 5 | [should-fix] | Double-tap Yes: on a claim miss, answer with a toast only; **don't** edit or overwrite the message | C4 | ✅ m9 |
| 6 | [should-fix] | Tell the worker the truth when the PIC wasn't notified; retry undelivered alerts (`telegram_message_id IS NULL`) from the evaluator for all types | C6 | open |
| 7 | [should-fix] | Wrap claim + alert insert (evaluator) in `conn.transaction()`; make the docs match | C5 | ✅ m9 |
| 8 | [should-fix] | Validate qty: at most 2 decimal places, `0 < qty < 1e8`; clear error text | C8 | open |
| 9 | [should-fix] | Ignore edited messages: add `filters.UpdateType.MESSAGE`; drop `allowed_updates=ALL_TYPES` | C7 | open |
| 10 | [should-fix] | Reply to unhandled text (the "tap /menu" hint); accept a typed number at the qty step | C10 | open |
| 11 | [should-fix] | Decide the restock rule (PIC-only, or everyone) and make typed and guided agree | S5 | open |
| 12 | [should-fix] | CI workflow with a Postgres service; move AI prompts/notes out of the root; reconcile Oracle vs GCP | §5 | open |
| 13 | [should-fix] | Register `application.add_error_handler` so unexpected exceptions still answer the callback | C11 | open |
| 14 | [optional polish] | `/count`: `SELECT … FOR UPDATE` inside `conn.transaction()` | C9 | open |
| 15 | [optional polish] | Add a two-connection concurrency test for the delta trigger and the claim | C11 | open |
| 16 | [optional polish] | Remove the Y/N text fallback, the `aliases` column, and the duplicate picker; consolidate search | §4 | open |
| 17 | [optional polish] | Extract a `stage_item_command` helper; `Literal` types; ruff + mypy | §5.5–6 | open |
| 18 | [optional polish] | `filters.ChatType.PRIVATE` on all handlers; `truststore` behind an env flag | S8, S10 | open |
| 19 | [optional polish] | Rewrite docstrings to drop milestone/KIV references | §4 | open |
| 20 | [optional polish] | Make the test DB fixture use autocommit + explicit cleanup for a few end-to-end tests, so prod transaction semantics are tested | C5 | open |

**Next up, by the same criteria:** S1 (one line, the token is still being logged), README + CI (#3, #12), then C6/N3 honest notification + retry (#6), then C10/N4 never go silent (#10).

---

## 7. Recommendations

### 7(a) Changes that fix real problems

**R1 — Acknowledge button (fixes C1, C2, S6).** ✅ *Implemented in milestone 9, with two changes from the sketch below: the button goes only on damage/missing alerts (requests and low-stock don't escalate), and the reply-to path was removed rather than kept as a fallback.* This is simpler than the reply-to matching it replaces, so the code gets shorter and correct at once.
```diff
# stockping/handlers/keyboards.py
+def build_ack_keyboard(alert_event_id: int) -> InlineKeyboardMarkup:
+    return InlineKeyboardMarkup([[InlineKeyboardButton("✅ Acknowledge", callback_data=f"ack:{alert_event_id}")]])

# stockping/handlers/reports.py  (_notify_pic) — and evaluator.py for reminders, reusing event.id
-        sent = await bot.send_message(chat_id=pic.telegram_id, text=message_text)
+        sent = await bot.send_message(chat_id=pic.telegram_id, text=message_text,
+                                      reply_markup=build_ack_keyboard(event.id))

# stockping/alert_events.py
-async def acknowledge_alert_event(conn, telegram_message_id: int) -> AlertEvent | None:
+async def acknowledge_alert_event(conn, alert_event_id: int) -> AlertEvent | None:
     ...
-            WHERE telegram_message_id = %s AND acknowledged_at IS NULL
+            WHERE id = %s AND acknowledged_at IS NULL

# stockping/handlers/alerts.py
+async def ack_callback(update, context):
+    query, worker = update.callback_query, context.user_data.get("worker")
+    if worker is None or worker.role != "pic":
+        await query.answer("Only the PIC can acknowledge alerts.", show_alert=True)
+        return
+    async with context.bot_data["pool"].connection() as conn:
+        event = await acknowledge_alert_event(conn, int(query.data.split(":", 1)[1]))
+    await query.answer("✅ Acknowledged." if event else "Already acknowledged.")
+    await query.edit_message_reply_markup(reply_markup=None)

# __main__.py
+    application.add_handler(CallbackQueryHandler(ack_callback, pattern=r"^ack:\d+$"))
```
After this, `_try_acknowledge` and precedence rule (1) in `plain_text_reply` can be deleted. **This is a spec change:** it replaces the reply-to acknowledgement in `docs/bot-spec.md` §4 ("any reply text counts") and removes rule (1) from the §7 precedence chain, so update both docs in the same commit. If you want to keep reply-to as well, the minimal fix is: check `worker.role == "pic"` in `_try_acknowledge`, and store reminder ids in a separate column instead of overwriting `telegram_message_id`.

**R2 — Stop leaking the token (S1).**
```diff
# __main__.py, after logging.basicConfig(...)
+    logging.getLogger("httpx").setLevel(logging.WARNING)
```
After deploying this, rotate the token in @BotFather if any existing logs have been shared.

**R3 — Guided no-results buttons (C3).** ✅ *Implemented in milestone 9, as written.*
```diff
# handlers/guided.py:543
                 if not items:
-                    await message.reply_text(_no_results_text(text), reply_markup=build_search_again_keyboard(flow))
+                    sent = await message.reply_text(_no_results_text(text), reply_markup=build_search_again_keyboard(flow))
+                    await set_pending_action_message_id(conn, worker.telegram_id, sent.message_id)
                     return True
```
Also add a test that asserts `set_pending_action_message_id` is awaited with the *new* message id. Nothing tests that today.

**R4 — Double-tap doesn't lie (C4).** ✅ *Implemented in milestone 9, as written (toast only).*
```diff
# handlers/confirm.py:191
         pending = await claim_pending_action(conn, worker.telegram_id, prompt_message_id=query.message.message_id)
         if pending is None:
-            await query.answer()
-            await query.edit_message_text(EXPIRED_TEXT)
+            await query.answer(EXPIRED_TEXT)   # toast only; leave the message text alone
             return
```
Don't also call `edit_message_reply_markup(None)` here. After tap 1's edit the buttons are already gone, so Telegram would raise `BadRequest: Message is not modified`, and this branch has no try/except. A genuinely expired prompt keeps its buttons, but tapping them only ever produces the toast, which is fine.

**R5 — Honest notification result + retry (C6).**
```diff
# handlers/reports.py
-async def _notify_pic(...) -> None:
+async def _notify_pic(...) -> bool:
     ...
-        return
+        return False          # no PIC / DM failed
+    return True

# reply builders take the outcome instead of assuming success
-def build_request_worker_reply(item, qty) -> str:
-    return f"📨 Request sent to PIC: {item_label(item, qty)}."
+def build_request_worker_reply(item, qty, notified: bool) -> str:
+    if notified:
+        return f"📨 Request sent to PIC: {item_label(item, qty)}."
+    return f"📨 Request recorded: {item_label(item, qty)}. ⚠️ PIC could not be notified — please tell them directly."
 (same pattern for build_report_worker_reply's "PIC notified." suffix)

# apply_request / apply_report
-    await _notify_pic(...)
-    return build_request_worker_reply(item, qty)
+    notified = await _notify_pic(...)
+    return build_request_worker_reply(item, qty, notified)
```
Then add one evaluator query: `alert_events WHERE telegram_message_id IS NULL AND acknowledged_at IS NULL AND created_at > now() - interval '1 day'` → send, then `set_alert_event_message_id`. This gives real at-least-once delivery for every type, and it also covers the low-stock "claim committed, send failed" gap.

**R6 — One transaction for claim + alert row (C5).** ✅ *Implemented in milestone 9, as written. The retry half is still open (R5, N3).*
```diff
# evaluator.py:run_low_stock_check
-    claims = await claim_low_stock_alerts(conn)
-    for claim in claims:
-        ...
-            event = await insert_alert_event(conn, ...)
+    to_send = []
+    async with conn.transaction():
+        await ensure_alert_state_rows(conn)
+        await rearm_recovered_items(conn)
+        for claim in await claim_low_stock_alerts(conn):
+            event = await insert_alert_event(conn, ...)
+            if event is not None:
+                to_send.append((claim, event))
+    for claim, event in to_send:            # network I/O outside the transaction
+        sent = await bot.send_message(...)
+        await set_alert_event_message_id(conn, event.id, sent.message_id)
```
Together with R5's retry, a failed send is picked up on the next tick instead of waiting 4 hours.

**R7 — Quantity bounds (C8).**
```diff
# handlers/common.py
+_MAX_QTY = Decimal("99999999.99")          # NUMERIC(10,2)
 def parse_qty(text: str) -> Decimal | None:
     try:
         value = Decimal(text)
     except InvalidOperation:
         return None
-    return value if value.is_finite() else None
+    if not value.is_finite() or abs(value) > _MAX_QTY or value != value.quantize(Decimal("0.01")):
+        return None
+    return value
```
Also make `build_qty_not_numeric_reply` say "a number with up to 2 decimals", and use `parse_qty` for the guided qty callback (`guided.py:495`) instead of a bare `Decimal(...)`.

**R8 — Ignore edits (C7).**
```diff
# __main__.py
+    MSG = filters.UpdateType.MESSAGE
-    application.add_handler(CommandHandler("use", use_command_entry))
+    application.add_handler(CommandHandler("use", use_command_entry, filters=MSG))
     ... (same for each CommandHandler)
-    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, plain_text_reply))
+    application.add_handler(MessageHandler(MSG & filters.TEXT & ~filters.COMMAND, plain_text_reply))
-    application.run_polling(allowed_updates=Update.ALL_TYPES)
+    application.run_polling(allowed_updates=[Update.MESSAGE, Update.CALLBACK_QUERY])
```
The `allowed_updates` change on its own already stops `edited_message` updates from reaching the bot. The per-handler `filters=MSG` is an extra safeguard in case someone widens `allowed_updates` later; you don't need both.

**R9 — Never go silent (C10).**
```diff
# handlers/alerts.py
 async def plain_text_reply(update, context):
     if await _try_acknowledge(update, context):
         return
     if await guided_text_reply(update, context):
         return
-    await confirmation_reply(update, context)
+    if await confirmation_reply(update, context):   # make it return bool
+        return
+    if context.user_data.get("worker") is not None:
+        await update.effective_message.reply_text("Tap /menu to log, request or report an item.")
```
In `guided_text_reply`, treat `step == "qty"` like `qty_text` so a typed `5` works.

**R10 — One restock rule (S5).** For a tool crib, the recommendation is: restock = PIC (or a new `storekeeper` role). Workers who receive a delivery use `/request` or tell the PIC. That's a one-line role check in `restock_command`, matching `guided.py:107`. If you keep it open, remove the guided restriction and state the reason in the README.

**R11 — Error handler (C11).**
```python
async def on_error(update, context):
    logger.exception("unhandled error", exc_info=context.error)
    if isinstance(update, Update) and update.callback_query:
        await update.callback_query.answer(DB_ERROR_TEXT, show_alert=True)
application.add_error_handler(on_error)
```

**R12 — `/count` atomicity (C9), cheap insurance.**
```diff
# handlers/pic.py:apply_count
-    async with conn.cursor() as cur:
-        await cur.execute("SELECT ... FROM items WHERE id = %s", (item_id,))
+    async with conn.transaction():
+        async with conn.cursor() as cur:
+            await cur.execute("SELECT ... FROM items WHERE id = %s FOR UPDATE", (item_id,))
         ...
-    result = await insert_transaction(...)
+        result = await insert_transaction(...)
```
Move the SELECT into `items.py` (`get_item_for_update`) while you're there: this is the only raw SQL in a handler, which breaks the project's own rule.

**R13 — Repo hygiene (portfolio).** Add `README.md`, add `.github/workflows/test.yml` (`services: postgres:16`, `uv sync --frozen`, `uv run pytest`), move `milestone_8.md`, `progress_mile1.md` and the Deployment_plan prompt block into `dev-notes/` (or delete them), and fix `architecture.md:34`.

**R14 — Concurrency test that proves the headline claim.** Two separate `AsyncConnection`s, each `BEGIN; INSERT use 1` on the same item, then commit both → assert `current_qty` dropped by 2. Do the same for `claim_low_stock_alerts` from two connections → exactly one claim. It's about 30 lines, and it turns the most impressive design claim into a tested fact.

### 7(b) Merely stylistic / preferential

- **Delete the Y/N plain-text fallback** (`confirm.py:217-255`) and precedence rule (3). Buttons alone are enough. (Preferential, but it removes complexity and the C7 surface.)
- **Merge the pickers and the search functions** (§4). One `search_items` that returns ranked candidates, used everywhere; typed commands auto-select only on an exact code match.
- **Drop `items.aliases`** until there's a command to manage it.
- **Extract a staging helper** to collapse the four near-identical staging handlers:
  ```python
  async def stage_item_command(update, context, *, action_type, item_query, build_prompt, extra_payload): ...
  ```
- **Types:** `TransactionType = Literal["use", "restock", ...]`, `AlertType = Literal[...]`, a `TypedDict` per payload shape, annotate `conn: AsyncConnection` and `bot: Bot` on the `apply_*` signatures.
- **Docstrings:** replace "KIV.md's now-settled … option (b)" with one sentence of present-tense rationale. Keep the good ones (trigger, `clock_timestamp`, atomic claim).
- **`.gitignore`'s `*.txt`** ignores every text file in the repo (a future `requirements.txt`, fixtures). Narrow it.
- **Tooling:** add `ruff` (format + lint) and optionally `mypy --strict` on `src/`.
- **`truststore`** behind an env flag; **`filters.ChatType.PRIVATE`** on handlers.
- **The guided note step** could be skipped by default (a "➕ Add note" button on the confirm prompt instead). It saves one tap per entry.

---

## 8. Design choices: is a Telegram bot the right product for this shop floor?

**Short answer: yes, a chat bot is the right interface for v1, and a native app would be the wrong one.** A web app is the right *second* interface (for the PIC), not a replacement.

**Why a bot fits a Malaysian CNC shop:**
- **Zero install beyond the messenger**, and it works on the cheap Android phones workers actually carry. No app-store approval, no updates, no logins. The registration model (Telegram user id + PIC adds you) is exactly as heavy as it needs to be.
- **Push notifications for free.** A web app can't reliably wake the PIC's phone for a damaged-tool alert. A native app can, but costs you a build pipeline and store accounts for 25 users.
- **The guided button flow is the right call** for mixed-literacy, often multilingual crews (Malay, Bangladeshi, Nepali, Myanmar and Indonesian workers are common on Malaysian shop floors). Tapping `6mm end mill → 2 → Skip → ✅` beats typing `/use CUT-EM-006-4F 2`.

**The honest caveats:**
1. **WhatsApp, not Telegram, is the default messenger in Malaysia.** Many workers will need to install Telegram just for this, which undercuts the "doesn't want to install anything" goal in `prd.md` §2. That's still the pragmatic choice: the WhatsApp Business Platform needs Meta business verification, pre-approved message templates, and per-conversation fees, while a Telegram bot is free and immediate. But confirm on day one that everyone has Telegram and is willing to use it, and budget an onboarding session.
2. **Phone use near running machines.** Many CNC shops restrict phones on the floor for safety or quality reasons. If so, the realistic setup is a **shared tablet at the tool crib** logged into one Telegram account, and that breaks the one-Telegram-user = one-worker identity model. Check this before rollout. If it applies, a small kiosk web page (pick your name → pick item → qty) against the same database is the better fit, and the ledger design carries over unchanged.
3. **Language.** Every string is English. A Bahasa Malaysia toggle for the ~20 worker-facing strings (`/menu`, prompts, errors) is cheap and will matter more than any feature in §6. Item names can stay in English: tooling people use English part names anyway.
4. **Speed vs. the "log usage in under 10 seconds" goal** (`prd.md` §6). The guided `/use` is search (type) → pick → qty → note/skip → ✅ = 4 taps plus typing, and the Yes at the end repeats choices already made. Good add-ons:
   - **QR stickers on bins/drawers** that open `t.me/<bot>?start=use_<item_id>`. Telegram deep links let the bot jump straight to the qty step. That's two taps from scanning to done, it needs no hardware, and it's about 20 lines on top of the existing guided flow.
   - Skip the note step by default (7(b)).
5. **The 2-minute TTL is tight for someone called away mid-flow** by a machine alarm. 5–10 minutes costs nothing here, because stale buttons are already protected by the message-id check.
6. **Silence is the worst UX failure for this audience** (C10). Every message should get *some* reply, even if it's "tap /menu".
7. **Single PIC = single point of failure.** When the PIC is on leave, low-stock and damage alerts go nowhere. A "backup PIC" (or a small Telegram group that receives the alerts) is worth more than most planned features.

**Verdict:** the chat-bot interface is practical and a good fit, *provided* the shop confirms Telegram adoption and phone-on-floor policy up front. For v2, add a read-only web dashboard for the PIC (history, exports, reorder list) over the same tables, as `architecture.md` §5 already plans. A native mobile app is not justified at 25 users.
