# Deployment Runbook

How to put StockPing on an **Oracle Cloud Always Free** VM. The bot and
Postgres run on the same box. This is the "how" for
[`Deployment_plan.md`](Deployment_plan.md), which explains the choice of
host. Oracle was the plan's fallback. It became primary because Google
Cloud asked for an RM120 prepayment from a Malaysian account at signup.
The scripts work on any Debian/Ubuntu machine, so only step 3 is
Oracle-specific. The Google Cloud variant is kept in the appendix.

Deploy from the **`prod`** branch. The VM tracks it, and `deploy/update.sh`
pulls from it.

Once it's running, day-to-day management (start/stop, logs, debugging,
database access from your laptop, teardown) is in
[`operations.md`](operations.md).

## What's in `deploy/`

| File | Purpose |
|---|---|
| `setup.sh` | One-time provisioning, safe to re-run: Postgres, uv, swap, DB role and database, schema (only into an **empty** DB), venv, env file, systemd units |
| `update.sh` | Fetch `prod` → refuse if `schema.sql` changed → fast-forward → `uv sync` → restart |
| `add-pic.sh` | Registers the first PIC directly in the DB. Everyone after that is added with `/adduser` from Telegram |
| `backup.sh` / `backup-now.sh` | `pg_dump` (daily via timer, or on demand) with local retention. Optional copy to a Google Cloud Storage bucket, GCP only |
| `heartbeat.sh` | Pings healthchecks.io every 5 min while the bot and DB are healthy |
| `stockping.env.example` | Production env template, installed to `/etc/stockping/stockping.env` |
| `systemd/` | `stockping.service` (`Restart=always`, never gives up), plus backup and heartbeat timers |

Layout on the VM:

| Path | What |
|---|---|
| `/opt/stockping` | The git checkout, owned by the `stockping` system user |
| `/etc/stockping/stockping.env` | Secrets and settings (0640 root:stockping). **The only file you edit by hand** |
| `/var/lib/stockping/stockping.bundle` | Where you upload the code bundle (no-GitHub deploys) |
| `/var/backups/stockping` | Daily `pg_dump` files |
| Postgres | Database `stockping`, role `stockping`, peer auth over the Unix socket. There's no DB password at all |

---

## Accounts you need

| # | Account / key | Required? | Cost | Used for |
|---|---|---|---|---|
| 1 | **Telegram bot via @BotFather**: your existing bot, or a new one | Yes | Free | `TELEGRAM_BOT_TOKEN` |
| 2 | **Oracle Cloud** Free Tier, upgraded to Pay As You Go | Yes | $0 within Always Free limits. **A card is required.** Signup places a small verification hold, and the Pay As You Go upgrade places a temporary **~USD 100 authorization hold**. Oracle reverses both; they're not charges | The VM |
| 3 | **healthchecks.io** | Strongly recommended | Free | Alerts you if the bot or the whole VM goes down |
| 4 | **GitHub** private repo | No. Step 2's bundle route needs no account | Free | Getting code onto the VM |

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
pick a display name and a username ending in `bot`. Copy the token.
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

## Step 2 — Package the code (git bundle)

A bundle is the whole `prod` branch packed into one file. There's no GitHub
account needed. On Windows, in `D:\stockping`:

```
git bundle create stockping.bundle prod
```

(`*.bundle` is gitignored.) You upload it to the VM in step 4.

*Prefer GitHub?* Push `prod` to a private repo, create a key on the VM with
`sudo -u stockping ssh-keygen -t ed25519 -N "" -f /var/lib/stockping/.ssh/id_ed25519`,
add its `.pub` as a read-only **Deploy key**, and in step 4 clone
`git@github.com:<you>/stockping.git` instead of the bundle. `update.sh`
works with either.

## Step 3 — Create the Oracle Cloud VM

1. **Sign up** at <https://www.oracle.com/cloud/free/> → *Start for free*.
   - **Home Region: Singapore** (`ap-singapore-1`). If a Malaysia region
     is offered, that works too. **The home region can't be changed
     later**, and Always Free VMs only run in it.
   - The card is only verified at this point. You're not charged.

2. **Upgrade to Pay As You Go (important).** Menu → *Billing & Cost
   Management* → *Upgrade and Manage Payment* → **Pay As You Go**.
   - **Why:** Oracle stops Always Free VMs it considers idle (CPU, network
     and memory all under 20% for 7 days). This bot is idle almost all the
     time. Pay As You Go accounts are exempt, and they still pay $0 while
     usage stays within Always Free limits.
   - Expect a temporary ~USD 100 authorization hold on the card, which
     Oracle reverses. How long your bank takes to release it is up to the
     bank.

3. **Budget alert (recommended):** *Billing & Cost Management → Budgets →
   Create Budget* → amount **1** (your billing currency) → alert at 100% to
   your email. If anything you create isn't free, you'll know within days.

4. **Create the VM:** Menu → *Compute → Instances → Create instance*:

   | Setting | Value | Why |
   |---|---|---|
   | Name | `stockping-vm` | |
   | Image | **Canonical Ubuntu 24.04** (*Change image*). The console picks the ARM build for the ARM shape | `setup.sh` targets Debian/Ubuntu |
   | Shape | *Change shape* → **Ampere** → `VM.Standard.A1.Flex`, **1 OCPU, 6 GB memory** | Always Free (up to 4 OCPU / 24 GB total). A small shape is more likely to find capacity |
   | Networking | *Create new virtual cloud network*, **public subnet**, **Assign a public IPv4 address: Yes** | The VM needs outbound internet for Telegram, and inbound SSH for you |
   | Add SSH keys | **Generate a key pair for me** → **Save private key** | Your only way in. Save it as e.g. `D:\keys\stockping-vm.key`. **Losing it locks you out** |
   | Boot volume | Default size | Always Free covers 200 GB of block storage in total |

   Click **Create**. When it shows *Running*, copy its **Public IP
   address**.

   **"Out of capacity for shape VM.Standard.A1.Flex"?** This is common in
   Singapore. You can:
   - try again later (capacity frees up during the day),
   - pick a different *Availability domain* if your region has more than
     one, or
   - use shape **`VM.Standard.E2.1.Micro`** (AMD, 1 GB RAM, also Always
     Free) with the regular x86 Ubuntu 24.04 image. That's the same size as
     Google's free VM, and `setup.sh` adds swap for it.

5. **Connect from Windows (PowerShell).** The first command stops
   Windows' SSH from refusing a key file that other users could read:

   ```powershell
   icacls D:\keys\stockping-vm.key /inheritance:r /grant:r "$($env:USERNAME):R"
   ssh -i D:\keys\stockping-vm.key ubuntu@<public-ip>
   ```

   Type `yes` at the first-connection fingerprint prompt. You're now on the
   VM as `ubuntu`, which can use `sudo`.

## Step 4 — Upload and unpack the code on the VM

**From Windows** (a second PowerShell window), upload the bundle:

```powershell
scp -i D:\keys\stockping-vm.key D:\stockping\stockping.bundle ubuntu@<public-ip>:~/
```

**On the VM:**

```bash
sudo useradd --system --create-home --home-dir /var/lib/stockping --shell /usr/sbin/nologin stockping
sudo apt-get update && sudo apt-get install -y git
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
- `SITE_TZ`: `Asia/Kuala_Lumpur`
- Leave `DATABASE_URL` as-is

Save with Ctrl+O, Enter, then Ctrl+X. Then:

```bash
sudo systemctl restart stockping
journalctl -u stockping -f
```

You should see `DB pool opened`, then polling log lines. Press Ctrl+C to
stop following the log (the bot keeps running).

**Now stop any local copy running with this token.**

## Step 7 — Register the PIC

1. The PIC sends `/start` to the bot. If they aren't registered, the reply
   says *"You're not registered… Your ID: 123456789"*.
2. On the VM:
   ```bash
   sudo bash /opt/stockping/deploy/add-pic.sh 123456789 Siti Aminah
   ```
3. The PIC sends `/start` again. That confirms registration, and it's also
   what allows the bot to DM them alerts: Telegram blocks bot DMs to
   anyone who hasn't started the bot (`docs/bot-spec.md` §4).
4. The PIC adds items with `/additem` and workers with
   `/adduser <telegram_id> <name> worker`. Each worker sends `/start`
   first to learn their ID.

## Step 8 — Downtime alerts (healthchecks.io)

`Restart=always` brings the bot back after crashes and reboots. Nothing
on the VM can tell you when the VM itself is down, though. healthchecks.io
covers that.

1. Sign up at <https://healthchecks.io> (free).
2. **Add Check** → name `stockping` → Period **5 minutes**, Grace **10
   minutes**. Copy its ping URL (`https://hc-ping.com/<uuid>`).
3. Integrations → **Email** (on by default) and/or **Telegram**.
4. On the VM, set `HEALTHCHECK_URL=https://hc-ping.com/<uuid>` in
   `/etc/stockping/stockping.env`. No restart needed. Test it:
   ```bash
   sudo systemctl start stockping-heartbeat && journalctl -u stockping-heartbeat -n 5
   ```

It reports **down** when the bot service isn't running, Postgres doesn't
answer, or no ping arrives at all (VM stopped, including an Oracle
idle-reclaim, or network gone).

## Step 9 — Off-box backups

Daily dumps land in `/var/backups/stockping` on the VM, kept 14 days.
They don't survive losing the VM. The simplest off-box copy is pulling them
to your PC now and then.

Once, on the VM, let `ubuntu` read the backups (log out and back in
afterwards):

```bash
sudo usermod -aG stockping ubuntu
```

Then from Windows PowerShell, whenever you like:

```powershell
mkdir D:\stockping-backups -Force
scp -i D:\keys\stockping-vm.key "ubuntu@<public-ip>:/var/backups/stockping/*.dump" D:\stockping-backups\
```

The timer runs at **19:00 UTC** (03:00 Malaysia time). Change `OnCalendar=`
in `deploy/systemd/stockping-backup.timer` if that's a bad time.

---

## Day-to-day operations

Connect: `ssh -i D:\keys\stockping-vm.key ubuntu@<public-ip>`

| Task | Command (on the VM) |
|---|---|
| Is it running? | `systemctl status stockping` |
| Live logs | `journalctl -u stockping -f` |
| Logs since yesterday | `journalctl -u stockping --since yesterday` |
| Restart | `sudo systemctl restart stockping` |
| Timers (next backup/heartbeat) | `systemctl list-timers 'stockping*'` |
| Backup right now | `sudo bash /opt/stockping/deploy/backup-now.sh` |
| SQL console | `sudo -u stockping psql -d stockping` |

### Deploying a new version

On Windows: merge the change into `prod`, rebuild and upload the bundle:

```powershell
cd D:\stockping
git bundle create stockping.bundle prod
scp -i D:\keys\stockping-vm.key stockping.bundle ubuntu@<public-ip>:~/
```

On the VM:

```bash
sudo install -o stockping -g stockping -m 644 ~/stockping.bundle /var/lib/stockping/stockping.bundle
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

To restore from a copy on your PC, `scp` it back to `~/` on the VM first,
then `sudo install -o stockping -m 644 ~/<file>.dump /var/backups/stockping/`.

### OS updates

Ubuntu cloud images apply security updates automatically
(`unattended-upgrades`). Reboot now and then (`sudo reboot`). The bot, the
DB and the timers all come back up on their own.

---

## Appendix — Google Cloud instead of Oracle

Only if the GCP prepayment isn't an obstacle for you. Everything is the same
except step 3:

- Google Cloud needs a billing account. Some Malaysian accounts are asked
  for a prepayment at signup (RM120 in our case), which is held as account
  credit.
- VM: **e2-micro**, region `us-east1` (closest free region to Telegram's
  Bot API in Amsterdam), **Debian 12**, **Standard persistent disk 30 GB**
  (the default *Balanced* isn't free), HTTP/HTTPS unchecked, access scope
  *Storage: Read Write* if you want GCS backups.
- Connect with the console's **SSH** button, and use its **Upload file**
  menu instead of `scp`.
- Off-box backups: create a GCS bucket in the same region and set
  `BACKUP_GCS_BUCKET=gs://<bucket>` in the env file. `backup.sh` then
  copies every dump there.
