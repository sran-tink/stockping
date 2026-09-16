# Progress Log

Concise, dated record of what shipped, milestone by milestone. Full rationale for
each decision lives in the commit messages and in `docs/bot-spec.md` /
`docs/data-model.md`; this file is just the "what and when."

## Milestone 7 — Confirm-before-write + multi-candidate item picker

- Every DB-affecting command (`/use`, `/restock`, `/request`, `/report`, `/additem`,
  `/setthreshold`, `/adduser`, `/count`) now stages a `pending_actions` row and asks
  for an inline **✅ Yes / ❌ No** before writing — nothing touches the ledger,
  `items`, or `workers` until confirmed. A plain-text `Y`/`N` reply still works too.
- Item lookup's fuzzy match now offers up to 3 candidates as tappable buttons
  ("Did you mean: ...") instead of a single text guess, when the query is
  ambiguous between several codes.
- New `pending_actions` table replaces the single-purpose `pending_confirmations`;
  atomic claim (`DELETE ... RETURNING`) prevents a redelivered/double-tapped
  confirm from writing twice.

## Milestone 8 — Role-aware `/menu` + guided flows + natural-language search

- `/menu` sends a role-aware inline keyboard; tapping an action either runs a
  read-only command in place or starts a guided flow.
- `/use`, `/request`, `/report`, `/restock`, `/stock` sent with **no arguments**
  (or tapped from `/menu`) start a guided flow: search → pick item (buttons) →
  quantity (buttons or free-text) → optional note → hands off into the exact
  same Yes/No confirm mechanism typed commands use. Typed commands with
  arguments are completely unchanged.
- New `search_items()`: natural-language item search (exact/partial code, name,
  alias, multi-word token match, fuzzy-suggestion fallback) — separate from the
  typed-command resolver (`resolve_item`), which is untouched.
- New `items.aliases` column (`TEXT[]`, empty by default) — schema support only;
  no aliases populated by application code. Owner adds them later via SQL.
- Guided `/restock` and `/stock` are PIC/admin-only; typed `/restock` stays open
  to any worker (pre-existing v1 trust-model decision, unchanged).

## Post-milestone-8 tuning

- Typed-command "did you mean" picker widened 3 → 5 candidates.
- Guided-flow search widened 5 → 10 candidates.
- `items.reorder_threshold` is now **nullable**: `none` (or `off`/`-`/`n/a`) on
  `/additem`/`/setthreshold` turns off the low-stock alert entirely for an item
  that routinely sits at 0 qty and isn't restocked on a schedule. The
  `current_qty <= reorder_threshold` check driving `/low` and the evaluator is
  NULL-safe in SQL, so these items are simply never selected.

## Operational notes

- The live database schema had drifted behind `schema.sql` across several past
  milestones (missing `digest_state`, `pending_actions`, then later `guided` as
  a valid `pending_actions.action_type` and `items.aliases`/nullable
  `reorder_threshold`). All schema catch-ups after the initial reset were
  applied as non-destructive `ALTER TABLE` statements — no data loss, verified
  by row counts before/after each change.
- The initial catch-up (pre-milestone-8) *did* require a full `schema.sql`
  reset (destructive) because the drift predated `pending_actions` entirely;
  this was confirmed with the project owner first, since the live DB held only
  test data at the time. The PIC (`workers` row) had to be re-registered
  manually afterward.
