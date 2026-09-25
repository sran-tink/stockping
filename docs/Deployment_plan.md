# Deployment Plan

How to host StockPing reliably, 24/7, for free (or as close to it as possible).

> **Implemented on the `prod` branch:** the scripts and systemd units are in
> `deploy/`, and the step-by-step runbook (including which accounts to create)
> is [`deployment.md`](deployment.md).
>
> **Decision update (2026-09-25): switched to the Oracle fallback.** Google
> Cloud asked for an RM120 prepayment when signing up from Malaysia, so the
> deployment now targets Oracle Cloud Always Free (Singapore home region,
> Ampere A1, Ubuntu 24.04). Two Oracle-specific points the analysis below
> predates:
> - The account must be upgraded to **Pay As You Go** (still $0 within
>   Always Free limits, ~USD 100 temporary card hold that's reversed).
>   Otherwise Oracle's idle-instance reclamation (CPU/network/memory
>   < 20% over 7 days) would stop this mostly-idle bot.
> - Region latency doesn't matter for this bot: the VM only talks to
>   Telegram's Bot API, which is hosted in Amsterdam, never directly to the
>   shop's phones.

## Constraints that shape everything below

- **Must stay running continuously.** The bot uses Telegram long-polling
  (not webhooks) and an in-process APScheduler evaluator that ticks every
  60s. Anything that spins a process down on idle (e.g. a "free" web service
  tier) breaks both — it stops receiving messages and stops firing low-stock
  alerts.
- **No inbound ports required.** Long-polling and the DB connection are both
  outbound-only from the bot's side. This means even a machine behind NAT
  with no public IP (a home/shop PC, a bare micro-VM) is a legitimate host —
  no port-forwarding, no TLS termination, no domain needed.
- **Load is tiny.** A handful of shop-floor workers, occasional messages, one
  60s scheduler tick. Even the smallest free compute tier is overkill.

## Recommendation

**Primary: Google Cloud `e2-micro` Always Free VM**, self-hosting both the
bot process and Postgres on the same box.

- Free forever (not a trial) in `us-west1`, `us-central1`, or `us-east1`.
- 1 shared vCPU / 1GB RAM is more than enough for this workload.
- Self-hosting Postgres on the same VM avoids a separate managed-DB cost and
  avoids cross-network DB latency — one box, $0/month.
- Chosen over Oracle Cloud's Always Free ARM VM (which offers far more
  headroom — up to 4 OCPU/24GB free) because GCP's free tier has a more
  consistent reliability track record; Oracle has a known history of
  capacity shortages in some regions and reclaiming/suspending seemingly-idle
  Always Free accounts.

**Fallback: Oracle Cloud Always Free Ampere A1 ARM VM** — use this if GCP
signup/verification is a blocker, or if the extra headroom (24GB RAM) becomes
useful later (e.g. running the DB backups or other tooling on the same box).
Same deployment shape as below.

**Not recommended for this app:** Render (free tier explicitly excludes
background workers, and free web services sleep after 15 min idle — fatal
for a long-polling bot), Railway (free-tier credit is too small for real
24/7 uptime), Fly.io (free allowance for new accounts ended in 2024; now
pay-as-you-go, ~$2–8+/mo minimum for an always-on machine).

## Options comparison (research, Sept 2026)

| Option | Cost | Always-on? | Notes |
|---|---|---|---|
| **Google Cloud e2-micro Always Free** | $0 forever | Yes | 1 shared vCPU / 1GB RAM, free forever in 3 US regions. Best reliability-to-cost ratio for this workload. |
| **Oracle Cloud Always Free** (Ampere A1 ARM) | $0 forever | Yes | Up to 4 OCPU / 24GB RAM free, permanently. Massive headroom, but capacity can be unavailable in some regions at signup time, and Oracle has a history of reclaiming seemingly-idle Always Free accounts. |
| **Self-hosted on an existing shop PC** | $0 | Depends on the PC/network | Genuinely free, simplest possible setup (no cloud account at all), but alerts stop firing whenever the PC or its internet connection is down. Best as a *secondary* option if a shop PC is already on all day anyway. |
| Neon (Postgres only) | $0 (free tier) | N/A — DB only | 0.5GB storage / 100 CU-hrs/month free, scale-to-zero. Only relevant if you want to host the bot's compute elsewhere and *not* self-host Postgres; adds cross-network latency and a cold-start delay after scale-to-zero. |
| Fly.io | ~$2–8/mo+ | Yes | Free tier for new accounts is gone (since 2024). Cheapest *paid* managed option if a managed platform is preferred over a raw VM. |
| Railway | $5/mo (Hobby), or ~$1/mo free credit | Marginal | The permanent free plan's $1/month credit is not enough to cover continuous 24/7 usage; Hobby ($5/mo) is the realistic floor if this route is chosen. |
| Render | $7/mo+ for a background worker | Yes (paid only) | Free tier has no background-worker instance type at all, and free web services sleep after 15 min idle. Unsuitable for this bot as-is without a webhook + external-cron rearchitecture. |

## Deployment steps (GCP e2-micro, or Oracle equivalent)

1. Provision the free-tier VM (Debian or Ubuntu image), note its external IP
   for SSH access only — no other inbound access is needed.
2. `apt install postgresql`, then run this repo's `schema.sql` once to create
   the schema (see `CLAUDE.md`'s Database section — no migration tool in v1).
3. Install `uv`, clone the repo, `uv sync --frozen`.
4. Copy `.env.example` to `.env` and fill in `TELEGRAM_BOT_TOKEN`,
   `DATABASE_URL` (pointing at `localhost` Postgres), and `SITE_TZ`.
5. Run the bot as a `systemd` service with `Restart=always` so it survives
   crashes and VM reboots automatically — this, not the cloud provider, is
   what actually makes it "always on."
6. Add basic failure visibility: a systemd `OnFailure=` unit, or a free
   external uptime check (e.g. UptimeRobot) so a crashed process doesn't
   silently stop alerting the PIC. (Since there's no HTTP endpoint to ping,
   this likely means a small heartbeat write to the DB checked externally,
   or just periodic `journalctl`/`systemctl status` review.)
7. Add a daily `pg_dump` cron job writing to local disk (and ideally
   off-box — e.g. free-tier object storage, or even emailing/syncing the
   dump elsewhere) since there's no managed-DB automatic backup here.

Net result: StockPing running 24/7 at **$0/month**, with the only ongoing
cost being occasional OS patching time.

## Prompt for a Claude Code session to execute this

Paste the block below into a Claude Code session that has access to this
repo and (if executing, not just prepping) SSH/console access to the target
VM:

```
I'm deploying StockPing (a Telegram inventory bot — Python 3.12/uv,
python-telegram-bot v20+ fully async, one shared psycopg3 AsyncConnectionPool
against Postgres, an in-process APScheduler evaluator ticking every 60s, no
web dashboard) to a free-tier always-on VM (Google Cloud e2-micro, or Oracle
Cloud Always Free ARM as a fallback) per docs/Deployment_plan.md in this repo.
Read that file and CLAUDE.md first.

The bot is long-polling (no inbound ports needed) and must run continuously
— a crashed or stopped process silently stops low-stock/damage alerts, so
this has to be genuinely always-on, not "best effort."

Please [choose one:]
(a) Prep the codebase for deployment: write a systemd unit file for running
    `uv run python -m stockping` with Restart=always, a deploy/setup script
    that installs Postgres + uv + runs schema.sql + syncs deps, verify
    .env.example has everything the unit file needs, and a daily pg_dump
    backup script + its own systemd timer. Don't invent new runtime
    dependencies — follow CLAUDE.md's constraints (env vars for secrets, one
    shared async connection pool, no ORM, no migration tool).
(b) Actually execute the deployment end-to-end against [VM details / SSH
    access provided separately], following the steps in
    docs/Deployment_plan.md, and report back what's running and how to check
    its status/logs afterward.

Ask me before running anything destructive (schema.sql against a live DB
with existing data, overwriting an existing systemd service, etc.).
```
