
# StockPing — Product Requirements Document (Rev 3.0)

## 1. Summary

StockPing is an internal, Telegram-based inventory tracking tool for small manufacturing or workshop teams. Workers log material usage, restocking, requests, and damage/missing reports through a chat bot. The system maintains a running stock ledger, and the Person-In-Charge (PIC) is automatically notified when stock runs low or when something is damaged or missing.

**One-line problem statement:** Shop-floor stock levels live in people's heads and paper logs, so shortages are discovered too late and nothing is accountable.

## 2. Users

| Persona | Access | Needs |
|---|---|---|
| **Worker** | Telegram bot only | Fast, low-friction logging while working; doesn't want to install anything or open a website |
| **PIC (Person-In-Charge)** | Telegram bot only (v1) | Real-time awareness of stock levels, low-stock alerts, damage/missing reports; accountability trail of who used what |

## 3. Functional Requirements

### Worker commands
- FR-1: `/use <item> <qty> [note]` — log consumption of an item
- FR-2: `/restock <item> <qty> [note]` — log a restock (PIC or authorized worker)
- FR-3: `/request <item> <qty> [note]` — request an item or restock; notifies PIC immediately
- FR-4: `/report <damaged|missing> <item> <qty> [note]` — report damaged or missing items; notifies PIC immediately
- FR-5: `/list [search]` — browse/search available items and current stock
- FR-6: `/help` — command reference

### PIC commands
- FR-7: `/low` — list all items at or below reorder threshold
- FR-8: `/stock <item>` — current stock and recent transaction history for an item
- FR-9: `/digest` — daily summary (transactions, low stock, outstanding requests)
- FR-10: `/additem`, `/setthreshold`, `/adduser`, and `/count` — item, threshold, worker, and stock-count management

### System behavior
- FR-11: All stock changes are recorded in an append-only ledger; current stock is derived from the ledger, never edited directly
- FR-12: Low-stock alerts fire within 2 minutes of the stock crossing its threshold — once per low-stock episode (re-armed when stock recovers above threshold), with a 4-hour re-alert while it stays low
- FR-13: Damage/missing reports and requests notify the PIC immediately, bypassing the scheduled check
- FR-14: Low-stock and damage notifications are idempotent — a retried event never double-notifies
- FR-15: Damage/missing reports escalate (repeat notification) if unacknowledged by the PIC within 30 minutes
- FR-16: Only registered Telegram users may use the bot; unknown senders get a "not registered" reply

## 4. Non-Functional Requirements (internal SLA)

| Target | Commitment |
|---|---|
| Alert latency | PIC notified within 2 minutes of threshold crossing (60-second evaluation cycle) |
| Data integrity | Zero silent loss — every worker action is committed to the ledger before any derived value changes |
| Availability | 99% during working hours (08:00–18:00 local); downtime outside hours is acceptable |
| Notification reliability | At-least-once delivery with idempotency keys; never duplicate for the same event |
| Auditability | Full history: who logged what, when, including damage/missing reports |

## 5. Out of Scope (v1)

- Web dashboard (deferred to v2; PIC uses bot commands)
- Approval workflow for requests (v1 requests are notification-only)
- Multi-site / multi-tenant support
- Barcode/RFID scanning, image attachments
- Email or push notifications (Telegram only)
- Natural-language logging via LLM (planned post-v1; bot-side only)

## 6. Success Criteria

- A worker can log usage in under 10 seconds from phone lock screen
- PIC receives a low-stock alert within 2 minutes of the triggering transaction
- Stock shown by the system matches a physical count (verified via `/count` and the `adjustment_up`/`adjustment_down` transaction types)
- 100% of damage/missing reports reach the PIC within 1 minute

## 7. Milestones

1. Bot skeleton: /start, /help, worker registration wired to Postgres
2. Ledger + /use, /restock commands
3. /request, /report + immediate PIC notifications
4. Evaluator: low-stock check + cooldown
5. PIC commands: /low, /stock, /digest
6. /list [search]