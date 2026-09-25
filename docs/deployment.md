# Deployment Runbook

How to put StockPing on a Google Cloud `e2-micro` Always Free VM. The bot
and Postgres run on the same box. This is the "how" for
[`Deployment_plan.md`](Deployment_plan.md), which explains why this host was
picked. The same steps work on Oracle Cloud's Always Free VM or any
Debian/Ubuntu machine. Only step 3 differs.

Deploy from the **`prod`** branch. The VM tracks it, and `deploy/update.sh`
pulls from it.

## What's in `deploy/`

| File | Purpose |
|---|---|
| `setup.sh` | One-time provisioning, safe to re-run: Postgres, uv, swap, DB role and database, schema (only into an **empty** DB), venv, env file, systemd units |
| `update.sh` | `git pull --ff-only` on `prod` → `uv sync` → restart. Refuses to restart if `schema.sql` changed |
| `add-pic.sh` | Registers the first PIC directly in the DB. Everyone after that is added with `/adduser` from Telegram |
| `backup.sh` / `backup-now.sh` | `pg_dump` (daily via timer, or on demand) with local retention and an optional copy to a GCS bucket |
| `heartbeat.sh` | Pings healthchecks.io every 5 min while the bot and DB are healthy |
| `stockping.env.example` | Production env template, installed to `/etc/stockping/stockping.env` |
| `systemd/` | `stockping.service` (`Restart=always`, never gives up), plus backup and heartbeat timers |

Layout on the VM:

| Path | What |
|---|---|
| `/opt/stockping` | The git checkout, owned by the `stockping` system user |
| `/etc/stockping/stockping.env` | Secrets and settings (0640 root:stockping). **The only file you edit by hand** |
| `/var/backups/stockping` | Daily `pg_dump` files |
| Postgres | Database `stockping`, role `stockping`, peer auth over the Unix socket. There's no DB password at all |

---

## Accounts you need

| # | Account / key | Required? | Cost | Used for |
|---|---|---|---|---|
| 1 | **Telegram bot via @BotFather**: your existing bot, or a new one just for production | Yes | Free | `TELEGRAM_BOT_TOKEN` |
| 2 | **GitHub** (or GitLab/Bitbucket): a private repo | No. Step 2's Option B (a git bundle uploaded through the browser) needs no account | Free | Getting the code onto the VM, and updating it |
| 3 | **Google Cloud** with a billing account attached | Yes | $0 if you stay in the free tier, **but a credit/debit card is required** to sign up | The VM |
| 4 | **healthchecks.io** | Strongly recommended | Free (20 checks) | Alerts you if the bot or the whole VM goes down |
| 5 | **GCS bucket** (same Google Cloud account) | Optional | Free up to 5 GB-month in US regions | Off-box copies of backups |

No other APIs or keys are needed. The bot makes outbound calls to
Telegram only.

---

## Step 1 — Choose the production Telegram bot

**Option A: use your existing bot.** Use the token already in your local
`.env`. Anyone who has already sent it `/start` (including the PIC) can
receive DMs right away. From go-live on, **never run the bot locally with
that token again** (see below). For development afterwards, create a second
test bot and put *its* token in your local `.env`.

**Option B: a new bot.** In Telegram, open **@BotFather** → `/newbot` →
pick a display name and a username ending in `bot` (e.g.
`acme_stockping_bot`). Copy the token it gives you (`123456789:AA...`).
Treat it like a password.

Optional, for either: `/setcommands` → pick the bot → paste:
   ```
   menu - Main menu
   use - Log item usage
   request - Request an item
   report - Report damaged/missing item
   restock - Record a restock
   stock - Check an item's stock
   list - List/search items
   help - Help
   ```

**Only one process may poll a token at a time** (`CLAUDE.md` Gotchas).
If a local copy and the VM run with the same token, they steal each other's
updates and Telegram returns `409 Conflict`. Whichever token production
uses, only the VM may run with it.

## Step 2 — Put the code somewhere the VM can pull from

This repo has no git remote yet.

**Option A: GitHub (recommended)**

1. On github.com → **New repository** → name `stockping` → **Private** →
   don't add a README, .gitignore or license (it must be empty).
2. On your Windows machine, in `D:\stockping`:
   ```
   git remote add origin https://github.com/<your-username>/stockping.git
   git push -u origin prod
   ```
   Push `master` and your other branches too if you want them backed up.
   The VM only needs `prod`. `.env` is gitignored, so your dev token isn't
   pushed. Check `git status` before pushing anyway.
3. You'll add the VM's read-only **deploy key** to this repo in step 4.

**Option B: no account (git bundle)**

A bundle is the whole `prod` branch packed into one file. On Windows, in
`D:\stockping`:

```
git bundle create stockping.bundle prod
```

(`*.bundle` is gitignored.) You upload this file to the VM in step 4 with
the browser SSH window's **Upload file** button (top-right gear/⋮ menu).
It lands in your home directory on the VM.

**To update later:** make a fresh bundle the same way, upload it, and
then on the VM:

```bash
sudo install -o stockping -g stockping -m 644 ~/stockping.bundle /var/lib/stockping/stockping.bundle
sudo bash /opt/stockping/deploy/update.sh
```

`update.sh` fetches from that file exactly as it would from GitHub.

## Step 3 — Create the Google Cloud VM

1. Sign up at <https://cloud.google.com/free> and attach a billing account
   (a card is required, even for Always Free).
2. **Set a budget alert first:** Billing → Budgets & alerts → Create budget
   → amount **$1** → email alerts at 50/90/100%. If something you create
   isn't free, you'll hear about it within days, not at the end of the
   month.
3. Create a project (e.g. `stockping`), then enable the **Compute Engine
   API** when prompted.
4. Compute Engine → VM instances → **Create instance**:

   | Setting | Value | Why |
   |---|---|---|
   | Name | `stockping-vm` | |
   | Region | `us-west1`, `us-central1` or `us-east1` | The only regions where e2-micro is Always Free |
   | Machine type | **e2-micro** (General purpose → E2 → Shared core) | Free tier |
   | Boot disk | **Debian 12**, disk type **Standard persistent disk**, **30 GB** | The console defaults to *Balanced*, which is **not** free. Change it |
   | Firewall | Leave *Allow HTTP/HTTPS* **unchecked** | The bot needs no inbound ports |
   | Access scopes (under Security / Identity and API access) | *Set access for each API* → **Storage: Read Write** | Only needed for off-box backups (step 9). Scopes can only be changed later with the VM stopped, so set this now if you might want it |
   | External IPv4 | Ephemeral (default) | The VM needs outbound internet to reach Telegram. Check the current [Free Tier page](https://cloud.google.com/free/docs/free-cloud-features#compute) for whether an external IP on the free e2-micro is billed. The $1 budget alert will catch it either way |

5. Click **Create**, then connect with the **SSH** button next to the VM
   (browser SSH). You can also use `gcloud compute ssh stockping-vm --zone <zone>`.

*Oracle Cloud fallback:* create an Always Free Ampere A1 VM with Ubuntu,
then continue from step 4 unchanged.

## Step 4 — Clone the repo on the VM

On the VM, as your normal (sudo-capable) user:

```bash
# Service user that runs the bot and owns the checkout
sudo useradd --system --create-home --home-dir /var/lib/stockping --shell /usr/sbin/nologin stockping
sudo apt-get update && sudo apt-get install -y git

# Read-only deploy key for the stockping user
sudo -u stockping mkdir -m 700 -p /var/lib/stockping/.ssh
sudo -u stockping ssh-keygen -t ed25519 -N "" -C stockping-vm -f /var/lib/stockping/.ssh/id_ed25519
sudo cat /var/lib/stockping/.ssh/id_ed25519.pub
```

Copy the printed `ssh-ed25519 ...` line to GitHub: repo → **Settings →
Deploy keys → Add deploy key**. Paste it and leave **Allow write access
unchecked**. Then:

```bash
sudo install -d -o stockping -g stockping /opt/stockping
sudo -u stockping -H env GIT_SSH_COMMAND="ssh -o StrictHostKeyChecking=accept-new" \
    git clone -b prod git@github.com:<your-username>/stockping.git /opt/stockping
```

**Option B (bundle) instead of the deploy key and GitHub clone above:** after
the `useradd` line, upload `stockping.bundle` (step 2), then:

```bash
sudo install -o stockping -g stockping -m 644 ~/stockping.bundle /var/lib/stockping/stockping.bundle
sudo install -d -o stockping -g stockping /opt/stockping
sudo -u stockping git clone -b prod /var/lib/stockping/stockping.bundle /opt/stockping
```

## Step 5 — Run setup

```bash
sudo bash /opt/stockping/deploy/setup.sh
```

This takes a few minutes, mostly apt and uv downloading Python 3.12. It
finishes by saying the bot is **not started yet** because the token is
empty. That's expected.

## Step 6 — Fill in the env file and start

```bash
sudo nano /etc/stockping/stockping.env
```

- `TELEGRAM_BOT_TOKEN`: the production token from step 1
- `SITE_TZ`: the shop's timezone, e.g. `Asia/Kuala_Lumpur`
- Leave `DATABASE_URL` as-is

```bash
sudo systemctl restart stockping
journalctl -u stockping -f
```

You should see `DB pool opened`, then polling log lines. Press Ctrl+C to
stop following the log (the bot keeps running).

**Now stop any local copy running with this token.** Your laptop should
only ever run the dev bot.

## Step 7 — Register the PIC

1. The PIC opens the new bot in Telegram and sends `/start`. The reply
   says *"You're not registered… Your ID: 123456789"*.
2. On the VM:
   ```bash
   sudo bash /opt/stockping/deploy/add-pic.sh 123456789 Siti Aminah
   ```
3. The PIC sends `/start` again. That confirms registration, and it's also
   what allows the bot to DM them alerts: Telegram blocks bot DMs to
   anyone who hasn't started the bot (`docs/bot-spec.md` §4).
4. The PIC adds items with `/additem` and workers with
   `/adduser <telegram_id> <name> worker`. Each worker also sends `/start`
   first to learn their ID.

## Step 8 — Downtime alerts (healthchecks.io)

`Restart=always` brings the bot back after crashes and reboots. Nothing
on the VM can tell you when the VM itself is down, though. healthchecks.io
covers that.

1. Sign up at <https://healthchecks.io> (free).
2. **Add Check** → name `stockping` → Period **5 minutes**, Grace **10
   minutes**. Copy its ping URL (`https://hc-ping.com/<uuid>`).
3. Integrations → add **Email** (on by default) and/or **Telegram**, so
   down alerts reach you or the PIC.
4. On the VM, set `HEALTHCHECK_URL=https://hc-ping.com/<uuid>` in
   `/etc/stockping/stockping.env`. No restart needed; the next timer run
   picks it up. Check with:
   ```bash
   sudo systemctl start stockping-heartbeat && journalctl -u stockping-heartbeat -n 5
   ```

It reports **down** when the bot service isn't running, Postgres doesn't
answer, or no ping arrives at all (VM off or network gone).

## Step 9 — Off-box backups (optional, recommended)

Daily dumps already land in `/var/backups/stockping` on the VM (kept 14
days). They don't survive losing the VM's disk. To also copy them to Cloud
Storage:

1. Cloud Storage → **Create bucket** → a globally unique name (e.g.
   `stockping-backups-<random>`) → **Region**, the same US region as the VM
   → storage class **Standard** → keep *public access prevention* on.
2. Optional: bucket → Lifecycle → **Delete object** when age > 60 days.
3. Confirm the VM's access scope has **Storage: Read Write**. VM details →
   *API and identity management*. If it doesn't: stop the VM → Edit →
   change the scope → start it.
4. Set `BACKUP_GCS_BUCKET=gs://<bucket-name>` in
   `/etc/stockping/stockping.env`, then test:
   ```bash
   sudo bash /opt/stockping/deploy/backup-now.sh
   ```
   The log should end with `Copied to gs://...`.

The timer runs at **19:00 UTC** (03:00 in UTC+8). Change `OnCalendar=` in
`deploy/systemd/stockping-backup.timer` if that's a bad time for your site.

---

## Day-to-day operations

| Task | Command (on the VM) |
|---|---|
| Is it running? | `systemctl status stockping` |
| Live logs | `journalctl -u stockping -f` |
| Logs since yesterday | `journalctl -u stockping --since yesterday` |
| Restart | `sudo systemctl restart stockping` |
| Timers (next backup/heartbeat) | `systemctl list-timers 'stockping*'` |
| List backups | `ls -lh /var/backups/stockping` |
| SQL console | `sudo -u stockping psql -d stockping` |

### Deploying a new version

On your machine: merge the change into `prod`, then push it
(`git push origin prod`), or with Option B build and upload a fresh bundle
(step 2). Then on the VM:

```bash
sudo bash /opt/stockping/deploy/update.sh
```

If the incoming commits change `schema.sql`, `update.sh` refuses to update
anything, and re-running it keeps refusing. **Never re-run `schema.sql` on
the live DB**, because it starts with `DROP TABLE ... CASCADE`. Take a
backup (`deploy/backup-now.sh`), apply the equivalent `ALTER TABLE`
statements by hand with `sudo -u stockping psql -d stockping`, then run
`sudo bash /opt/stockping/deploy/update.sh --schema-applied`.

### Restoring a backup

```bash
sudo systemctl stop stockping
sudo -u stockping pg_restore --clean --if-exists --no-owner -d stockping /var/backups/stockping/stockping-<stamp>.dump
sudo systemctl start stockping
```

(From GCS, first run `sudo -u stockping gcloud storage cp gs://<bucket>/stockping-<stamp>.dump /var/backups/stockping/`.)

### OS updates

GCP's Debian images apply security updates automatically
(`unattended-upgrades`). Reboot now and then (`sudo reboot`). The bot, the
DB and the timers all come back up on their own.
