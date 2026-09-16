-- StockPing database schema
-- Applied with: psql -d stockping -f schema.sql
-- Safe to re-run: drops everything first, then recreates it. No migration tool in
-- v1 — this file is the single source of truth for the schema.
-- See docs/data-model.md for the full rationale behind each table and trigger.

BEGIN;

DROP TABLE IF EXISTS pending_actions, pending_confirmations, digest_state, item_alert_state, alert_events, transactions, items, workers CASCADE;
DROP FUNCTION IF EXISTS apply_stock_delta() CASCADE;
DROP FUNCTION IF EXISTS guard_items_current_qty() CASCADE;

-- ── workers ─────────────────────────────────────────────────────────────
-- Registration is manual in v1: a PIC/admin inserts a row directly (see
-- docs/bot-spec.md §2). telegram_id is Telegram's numeric user ID, not a
-- phone number — see KIV.md #3.
CREATE TABLE workers (
    id          SERIAL PRIMARY KEY,
    telegram_id BIGINT NOT NULL UNIQUE,
    name        TEXT NOT NULL,
    role        TEXT NOT NULL CHECK (role IN ('worker', 'pic')),
    is_active   BOOLEAN NOT NULL DEFAULT true,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- v1 assumes exactly one active PIC (bot-spec.md §4) — multiple active PICs
-- are undefined (which one gets DM'd, which ack resolves an alert). This
-- index makes that assumption a hard guarantee instead of a convention.
CREATE UNIQUE INDEX idx_workers_single_active_pic ON workers ((role)) WHERE role = 'pic' AND is_active;

-- ── items ───────────────────────────────────────────────────────────────
-- current_qty is a derived cache — see the trigger below. It is NOT NULL:
-- a NULL there would make the low-stock comparison evaluate to NULL, and
-- the item would silently never alert.
-- reorder_threshold is deliberately NULLable: NULL means "no low-stock
-- alert for this item" (some items sit at 0 qty routinely and aren't
-- restocked on a schedule, so a threshold check isn't meaningful for
-- them) — set via /additem's or /setthreshold's "none" keyword. The same
-- `current_qty <= reorder_threshold` comparison that drives alerting is
-- NULL-safe in SQL and simply never matches for these items; Python code
-- reading this column must guard for None explicitly instead.
-- aliases: owner-managed search keywords (milestone 8, bot-spec.md §6a).
-- Empty by default and never populated by application code — the PIC/owner
-- adds them manually later via direct SQL once alias support is safe to
-- use. search_items (stockping.items) matches against this when non-empty;
-- resolve_item (the typed-command exact/fuzzy resolver) does not use it.
CREATE TABLE items (
    id                SERIAL PRIMARY KEY,
    code              TEXT NOT NULL UNIQUE,
    name              TEXT NOT NULL,
    unit              TEXT NOT NULL,
    current_qty       NUMERIC(10, 2) NOT NULL DEFAULT 0,
    reorder_threshold NUMERIC(10, 2),
    is_active         BOOLEAN NOT NULL DEFAULT true,
    aliases           TEXT[] NOT NULL DEFAULT '{}',
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- ── transactions (append-only ledger) ──────────────────────────────────
-- NEVER UPDATE or DELETE rows in this table. The application only INSERTs.
-- qty is always positive; direction comes from type (see apply_stock_delta
-- below). current_qty may go negative by design — there is deliberately no
-- constraint here preventing it.
CREATE TABLE transactions (
    id         SERIAL PRIMARY KEY,
    item_id    INTEGER NOT NULL REFERENCES items (id),
    worker_id  INTEGER NOT NULL REFERENCES workers (id),
    type       TEXT NOT NULL CHECK (type IN ('use', 'restock', 'adjustment_up', 'adjustment_down', 'damage', 'missing', 'request')),
    qty        NUMERIC(10, 2) NOT NULL CHECK (qty > 0),
    note       TEXT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- ── alert_events ────────────────────────────────────────────────────────
-- idempotency_key format depends on type — see docs/data-model.md §2.
-- Reported events (damage/missing/request) key on the transaction id;
-- low-stock keys on the alert claim. Never key on a date: two events for
-- the same item on the same day would collide and the second would be
-- silently dropped by the UNIQUE constraint.
CREATE TABLE alert_events (
    id                  SERIAL PRIMARY KEY,
    item_id             INTEGER NOT NULL REFERENCES items (id),
    type                TEXT NOT NULL CHECK (type IN ('low_stock', 'damage', 'missing', 'request')),
    idempotency_key     TEXT NOT NULL UNIQUE,
    message             TEXT NOT NULL,
    acknowledged_at     TIMESTAMPTZ,
    escalation_count    INTEGER NOT NULL DEFAULT 0,
    last_notified_at    TIMESTAMPTZ,
    telegram_message_id BIGINT,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- ── item_alert_state ────────────────────────────────────────────────────
-- One row per (item, alert_type). Tracks the evaluator's arm/cooldown state:
-- an item alerts once per low-stock episode (is_armed -> false on alert),
-- re-arms once stock recovers above threshold, and re-alerts after 4 hours
-- even while still armed-false. See docs/data-model.md §2 for the claim
-- query the evaluator runs against this table each tick.
CREATE TABLE item_alert_state (
    item_id      INTEGER NOT NULL REFERENCES items (id),
    alert_type   TEXT NOT NULL,
    last_sent_at TIMESTAMPTZ,
    is_armed     BOOLEAN NOT NULL DEFAULT true,
    PRIMARY KEY (item_id, alert_type)
);

-- ── pending_actions ─────────────────────────────────────────────────────
-- Generalized scratch state for "stage a DB-affecting action, confirm via
-- Yes/No before writing" (docs/bot-spec.md §4a) — replaces the
-- single-purpose pending_confirmations table (that only ever staged a
-- /use overshoot). Every DB-affecting command now stages a row here
-- instead of writing immediately. One row per sender; a new pending
-- action from the same sender overwrites the old one; rows older than
-- ~2 minutes are treated as expired by the app.
--
-- No FK to items: the item id (when there is one) lives inside payload,
-- since this is 2-minute scratch state, not a durable reference — an
-- apply function must treat "item vanished since staging" as a plain
-- not-found, not a crash.
--
-- prompt_message_id records which sent message carries the row's inline
-- buttons. It's required (matched exactly) on the button-tap confirm path
-- so a stale button under an old, already-superseded message can never
-- apply a newer staged action — see stockping.pending_actions.claim_pending_action.
-- It's omitted on the plain-text Y/N fallback path, which has no message
-- to match against.
CREATE TABLE pending_actions (
    telegram_id       BIGINT PRIMARY KEY,
    action_type       TEXT NOT NULL CHECK (action_type IN (
                          'use', 'restock', 'request', 'report',
                          'additem', 'setthreshold', 'adduser', 'count',
                          'pick_item', 'guided'
                      )),
    payload           JSONB NOT NULL,
    prompt            TEXT NOT NULL,
    prompt_message_id BIGINT,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- ── digest_state ────────────────────────────────────────────────────────
-- Single-row table tracking whether today's digest push has already gone
-- out. /digest stays a PIC-pull command too; this only drives the
-- once-daily push the evaluator does on top of it (KIV.md's now-settled
-- "digest is pull-only" decision, option b) — riding the existing
-- 60-second evaluator tick instead of a second scheduled job
-- (architecture.md §3).
CREATE TABLE digest_state (
    id           SMALLINT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    last_sent_on DATE
);

INSERT INTO digest_state (id) VALUES (1);

-- ── Stock derivation ────────────────────────────────────────────────────
-- current_qty is maintained by this trigger and never written by
-- application code. It applies the new row's delta rather than
-- re-summing the ledger: current_qty on the right-hand side refers to the
-- target row, so Postgres re-reads it after taking the row lock, and
-- concurrent inserts against the same item serialize correctly. A trigger
-- that instead did `SELECT SUM(...) FROM transactions` would be unsafe
-- under Postgres's default READ COMMITTED — a second concurrent insert's
-- subquery cannot see the first transaction's uncommitted ledger row, so
-- it would compute a total missing that write and overwrite current_qty
-- with it. This is safe as a delta only because the ledger is
-- append-only — see docs/data-model.md §3 for the full explanation.
CREATE FUNCTION apply_stock_delta() RETURNS trigger AS $$
BEGIN
    UPDATE items SET current_qty = current_qty + (CASE
        WHEN NEW.type IN ('restock', 'adjustment_up') THEN NEW.qty
        WHEN NEW.type IN ('use', 'damage', 'missing', 'adjustment_down') THEN -NEW.qty
        ELSE 0
    END)
    WHERE items.id = NEW.item_id;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER on_transaction_insert
    AFTER INSERT ON transactions
    FOR EACH ROW EXECUTE FUNCTION apply_stock_delta();

-- Guard: reject any direct UPDATE of current_qty that didn't come from
-- apply_stock_delta(), so no application code path can bypass the ledger.
-- pg_trigger_depth() is 1 when this fires directly off an application
-- UPDATE, and 2+ when it fires as a side effect of apply_stock_delta()'s
-- UPDATE (itself already running inside the transactions AFTER INSERT
-- trigger).
CREATE FUNCTION guard_items_current_qty() RETURNS trigger AS $$
BEGIN
    IF pg_trigger_depth() < 2 AND NEW.current_qty IS DISTINCT FROM OLD.current_qty THEN
        RAISE EXCEPTION 'current_qty must not be written directly — insert into transactions instead';
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER guard_current_qty_write
    BEFORE UPDATE ON items
    FOR EACH ROW EXECUTE FUNCTION guard_items_current_qty();

-- ── Indexes ─────────────────────────────────────────────────────────────
-- idx_alert_events_key is omitted deliberately: the inline UNIQUE on
-- idempotency_key above already creates it.
CREATE INDEX idx_transactions_item_created ON transactions (item_id, created_at DESC);
CREATE INDEX idx_transactions_worker ON transactions (worker_id);
CREATE INDEX idx_alert_events_message ON alert_events (telegram_message_id);

COMMIT;
