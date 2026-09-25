# Milestone 8 — Inline Menu, Guided Flows, and Item Matching

## Task

Implement this milestone in the existing StockPing repository.

StockPing is a Python + PostgreSQL Telegram bot for a tooling/engineering workshop. Workers use it to record inventory usage, request stock, report damaged/missing items, and check stock. PIC/admin users can restock, view low-stock items, and view the daily digest.

The goal is to let workers use a guided Telegram flow and search naturally by item name, size, or code instead of needing to memorise internal item codes.

Examples of intended item input:

```text
6mm end mill
M6 screw
CNMG
EDM wire
coolant
bearing 6204
CUT-EM-006-4F
```

---

## Non-negotiable constraints

1. **Do not break, rename, or change the syntax of existing typed commands.**

```text
/start
/help
/use <item> <qty> [note]
/restock <item> <qty> [note]
/request <item> <qty> [note]
/report <damaged|missing> <item> <qty> [note]
/list [search]
/low
/stock <item>
/digest
/additem <code> <unit> <threshold> <name...>
/setthreshold <item> <qty>
/adduser <telegram_id> <name> <role>
/count <item> <actual_qty>
```

Examples that must still work:

```text
/use CUT-EM-006-4F 2 Finish milling
/restock EDM-WIRE-025 5 Supplier delivery
/request CUT-EM-010-4F 3 Urgent mould job
/report damaged CUT-TAP-M08 1 Broken during threading
/stock CUT-EM-006-4F
```

2. **Reuse existing callback routing, confirmation buttons, conversation/state handling, stale/expired callback handling, permission checks, transaction logic, and alert logic.** These were implemented in earlier milestones.

3. **Do not duplicate database/stock-update logic in callback handlers.** Typed commands and guided workflows must call the same shared validation and business logic.

```text
Typed command ─┐
               ├── shared inventory logic ── PostgreSQL
Guided flow ──┘
```

4. Use **inline keyboards only** in this milestone. Do **not** add a persistent `ReplyKeyboardMarkup`; that is a later milestone.

5. Do not add a web dashboard, QR/RFID, ERP/supplier integration, purchasing automation, frontend framework, external API, LLM, embeddings, RAG, or vector search.

---

## Work in one flow

First inspect the repository: handlers, callback patterns, conversation/state flow, database schema, repositories/services, current item search, fuzzy matching, role checks, transaction logic, tests, and migrations.

Then provide a concise **Milestone 8 inspection summary** in your response, but continue directly to implementation. Do not wait for approval.

The summary must state:

```text
- Current command/callback/state architecture found
- Existing item search files/functions and fields searched
- Current matching method: exact / partial / case-insensitive / token / fuzzy
- Existing fuzzy matching: Yes or No, and how it works if Yes
- Existing alias support: Yes or No
- Whether aliases can be supported without migration, or whether a migration is needed
- Any migration/deployment risk before applying it
- The minimal implementation approach chosen
```

If a proposed change would require a broad redesign, new external dependency, destructive migration, or uncertain deployment action, do not make that change. Keep the existing behaviour and document the deferred work.

---

## Feature 1 — Inline `/menu`

Add `/menu` using an inline keyboard.

### Worker menu

```text
StockPing Menu
Choose an action:

[📦 Use Item]       [📩 Request Stock]
[⚠️ Report Issue]   [🔎 Check Stock]
[❓ Help]
```

### PIC/admin menu

```text
StockPing Menu
Choose an action:

[📦 Use Item]       [➕ Restock]
[📩 Request Stock]  [🔎 Check Stock]
[⚠️ Report Issue]   [📉 Low Stock]
[📋 Daily Digest]   [❓ Help]
```

Use compact callback values consistent with existing project conventions, for example:

```text
menu:use
menu:request
menu:report
menu:stock
menu:restock
menu:low
menu:digest
menu:help
```

Menu actions must invoke existing command behaviour or reusable guided-flow entry functions. Enforce PIC/admin permission again in callback handlers; hiding buttons is not enough.

---

## Feature 2 — Guided workflows

### Hybrid command behaviour

Keep existing shortcuts unchanged. Add guided mode only when required arguments are missing.

```text
/use <item> <qty> [note]       -> existing typed shortcut
/use                            -> guided flow

/request <item> <qty> [note]   -> existing typed shortcut
/request                        -> guided flow

/report <type> <item> <qty>    -> existing typed shortcut
/report                         -> guided flow

/restock <item> <qty> [note]   -> existing typed shortcut
/restock                        -> guided flow, PIC/admin only

/stock <item>                   -> existing typed shortcut
/stock                          -> guided search/lookup
```

### Guided `/use`

```text
/use or menu:use
→ Ask user to type item name, size, or code
→ Search and show up to 5 item buttons
→ User selects item
→ Show current available balance and unit
→ Quantity buttons: [1] [2] [3] [Other quantity]
→ Optional note with [Skip]
→ Show final [Confirm Use] / [Cancel]
→ Call shared existing usage logic
→ Show updated balance and preserve low-stock alerts
```

### Guided `/request`

```text
/request or menu:request
→ Search/select item
→ Select/type quantity
→ Optional note with [Skip]
→ [Send Request] / [Cancel]
→ Call shared existing request logic
→ Confirm request was logged/sent
```

A request must not deduct stock.

### Guided `/report`

```text
/report or menu:report
→ Select [Damaged] / [Missing] / [Cancel]
→ Search/select item
→ Select/type quantity
→ Optional note with [Skip]
→ [Submit Report] / [Cancel]
→ Call shared existing report logic
→ Confirm report was logged/sent
```

Keep existing rules for how damaged/missing reports affect stock. Do not redesign those rules.

### Guided `/restock`

```text
/restock or menu:restock
→ PIC/admin permission check
→ Search/select item
→ Select/type quantity
→ Optional note with [Skip]
→ [Confirm Restock] / [Cancel]
→ Call shared existing restock logic
→ Show updated balance
```

Normal workers must receive a clear, friendly permission message.

### Guided `/stock`

```text
/stock or menu:stock
→ Search/select item
→ Show item name, code, current balance/unit, threshold,
  low-stock status, location if available, and existing recent history
→ No stock change
```

### Flow rules

- Never change stock before final confirmation.
- Cancel must clear temporary state and create no transaction.
- Repeated Confirm taps or stale callbacks must not create duplicate transactions.
- Use current stale/expired callback handling.
- Use existing validation for quantity, stock availability, roles, alerts, and transaction history.
- Show clear user-facing messages; never expose stack traces or raw SQL errors.

---

## Feature 3 — Search and recommendations

Workers must be able to find items without knowing the internal code.

### Required search order

Use the simplest safe approach that fits the existing implementation:

1. Exact active item code.
2. Case-insensitive partial item code.
3. Case-insensitive item-name match.
4. Case-insensitive partial/token item-name match where practical.
5. Alias/keyword fields when present.
6. Fuzzy matching only as described below.

Requirements:

- Return at most **5** candidates.
- Show human-readable labels, not codes only.
- Do not auto-select ambiguous results.
- The user must tap/select the item before a workflow continues.
- Search must use current repository/ORM style or parameterised SQL.
- Search only active items if the schema has an active/inactive status.

Example result:

```text
Which item do you mean?

[Carbide End Mill 6mm 4 Flute — 12 pcs]
[Ball Nose End Mill 6mm — 7 pcs]
[Roughing End Mill 6mm — 4 pcs]
[Cancel]
```

No-result response:

```text
No item found for “<search text>”.

Try a shorter name, size, or item code.
Examples: 6mm end mill, M6 screw, EDM wire, coolant.

[Search Again] [Cancel]
```

### Aliases: owner-managed data

The project owner will manually add aliases to existing items later, if alias support is safe.

Claude Code must **not**:

- Invent aliases.
- Populate, generate, import, or backfill aliases for existing items.
- Change existing item names or codes.
- Build an alias-management UI.

Claude Code may:

- Reuse existing alias/keyword/search fields if they exist.
- Make search include aliases when values are present.
- Add only minimal empty alias-support capability if a migration is small, safe, and consistent with the repository’s existing migration process.

If a migration is needed, state what it changes and its impact in the inspection summary before applying it. Do not migrate if it is non-trivial or risky.

Existing records with no aliases must continue working normally.

### Fuzzy matching

First report whether fuzzy matching already exists and how it works.

- If it exists, preserve it unless a documented issue requires a small change.
- If it does not exist, implement reliable exact/partial search first.
- Add fuzzy matching only if it is safe, local, and low-risk in the current codebase.
- If `pg_trgm` or another migration/extension is proposed, explain the extension/index/threshold/deployment impact in the inspection summary before applying it.
- If fuzzy matching adds meaningful deployment complexity, defer it and document why.

Fuzzy matching is suggestion-only. It may help with minor typos:

```text
coolent -> coolant
endmil -> end mill
bering 6204 -> bearing 6204
```

It must never automatically select an item or create/modify stock.

---

## Callback and temporary state

Use compact callback data, for example:

```text
use:item:42
use:qty:1
use:qty:other
use:note:skip
use:confirm
use:cancel

request:item:42
report:type:damaged
report:type:missing
restock:item:42
```

Do not place full item names, notes, or large payloads in callback data.

Reuse existing state handling. Temporary state may contain:

```text
flow
selected_item_id
selected_quantity
note
report_type
confirmation_token
completed
```

Acknowledge callback queries promptly and clear state on cancellation/completion.

---

## Minimal help update

Update `/help` to mention the new guided path:

```text
Use /menu to choose an action.

You can also use typed shortcuts, for example:
/use CUT-EM-006-4F 2

To find an item, type a name, size, or code:
6mm end mill, M6 screw, EDM wire, coolant.
```

The Help button must use the same help logic/content.

---

## Required tests

Follow the repository’s existing test conventions. Add/update focused tests for:

1. Typed `/use`, `/restock`, `/request`, `/report`, and `/stock` remain functional.
2. `/menu` shows appropriate actions by role.
3. `/use` without arguments starts guided item search.
4. Search returns expected candidates and at most 5 results.
5. Ambiguous search requires explicit item selection.
6. Cancelling guided usage creates no transaction.
7. Confirming guided usage creates exactly one transaction.
8. Repeated/stale confirm cannot create a duplicate transaction.
9. Workers cannot complete guided restock.
10. PIC/admin users can complete guided restock.
11. Existing low-stock alerts still work after guided use.
12. If alias support is present, manually added aliases are searchable and items without aliases still work.

Do not require a live Telegram token or external service for unit tests.

---

## Final response required

After implementation, report:

1. The concise inspection summary.
2. Files changed and why.
3. Existing commands verified as backward compatible.
4. Guided flows completed.
5. Alias support status: already existed / added empty support / unchanged.
6. Clear confirmation that no aliases were populated or generated.
7. Fuzzy matching status: already existed / preserved / changed / newly added / deferred.
8. Any migration/configuration commands and rollback notes.
9. Exact test commands run and their results.
10. Known limitations and the recommended next milestone.

Do not claim completion if tests fail; state the failures clearly.