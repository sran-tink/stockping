# Operations Guide

Day-to-day management of the production StockPing deployment: how it's set
up, how to run and debug it, how to reach the database from your laptop, and
how to tear it all down. First-time setup is in
[`deployment.md`](deployment.md). This guide assumes that setup is done.

---

## 1. How it's set up

```
 Workers' / PIC's phones
          │  Telegram app
          ▼
 Telegram servers ◀──── long polling (outbound HTTPS only) ────┐
                                                               │
 Oracle Cloud VM (Singapore, Always Free, Ubuntu 24.04)        │
 ┌─────────────────────────────────────────────────────────────┴──┐
 │  stockping.service (systemd, Restart=always)                    │
 │    └─ python -m stockping: bot handlers + 60s evaluator         │
 │          │ Unix socket, peer auth (no password)                 │
 │          ▼                                                      │
 │  PostgreSQL 16: database `stockping`                           │
 │                                                                 │
 │  stockping-backup.timer     daily pg_dump at 19:00 UTC          │
 │  stockping-heartbeat.timer  healthchecks.io ping every 5 min    │
 └─────────────────────────────────────────────────────────────────┘
          ▲
          │ SSH (port 22, key file only), from your laptop
```

| Thing | Where / what |
|---|---|
| VM | Oracle Cloud, shape `VM.Standard.E2.1.Micro` (1 GB RAM + 1 GB swap), Ubuntu 24.04, login user `ubuntu` |
| SSH key | `D:\keys\stockping-vm.key` on your laptop. **Losing it locks you out** (recovery: section 6.8) |
| Code | `/opt/stockping`, a git checkout of the `prod` branch, owned by the `stockping` system user |
| Code source | `/var/lib/stockping/stockping.bundle` (uploaded from your laptop; no GitHub) |
| Settings and secrets | `/etc/stockping/stockping.env`: bot token, `SITE_TZ`, healthcheck URL |
| Bot service | `stockping.service`: starts on boot, restarts 10 s after any crash, never gives up |
| Database | PostgreSQL 16 on the VM. DB `stockping`, owned by role `stockping`. Not reachable from the internet |
| Backups | `/var/backups/stockping/stockping-<UTC time>.dump`, daily, kept 14 days |
| Logs | systemd journal (persistent, capped at 200 MB). **Times are UTC**; Malaysia time is UTC+8 |

---

## 2. Connecting from your laptop (PowerShell)

Paste this at the start of every PowerShell session. Use your VM's public
IP from the Oracle console (Instance details → *Public IP address*):

```powershell
$ip  = '<public-ip>'
$key = 'D:\keys\stockping-vm.key'
function sp  { ssh    -i $key "ubuntu@$ip" @args }   # sp            → log in to the VM
                                                     # sp "command"  → run one command, print the output
function spt { ssh -t -i $key "ubuntu@$ip" @args }   # spt "command" → same, for interactive commands (nano, psql, journalctl -f)
```

To keep these across sessions, put them in your PowerShell profile:
`notepad $PROFILE`. If the file doesn't exist, first run
`New-Item -ItemType File -Path $PROFILE -Force`, which is safe only when
it doesn't exist yet. If PowerShell then says *running scripts is disabled*,
run `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned` once.

Examples:

```powershell
sp                                                        # interactive shell on the VM (exit with: exit)
sp "systemctl is-active stockping"                        # one-shot command
spt "journalctl -u stockping -f"                          # live log (Ctrl+C to stop)
scp -i $key D:\somefile.txt "ubuntu@${ip}:~/"             # upload a file
scp -i $key "ubuntu@${ip}:~/somefile.txt" D:\Downloads\   # download a file
```

Every command in this guide marked **VM** runs inside `sp` (or as `sp "..."`).
**PS** means your laptop's PowerShell.

---

## 3. Running the bot

| Task | Command (VM) |
|---|---|
| Status (running? since when? last log lines) | `systemctl status stockping` |
| Just "active"/"inactive" | `systemctl is-active stockping` |
| Start | `sudo systemctl start stockping` |
| Stop (**stays stopped until you start it, or until the VM reboots**) | `sudo systemctl stop stockping` |
| Restart (after editing settings, or when it misbehaves) | `sudo systemctl restart stockping` |
| Stop and **don't** start on boot | `sudo systemctl disable --now stockping` |
| Start and start on boot again | `sudo systemctl enable --now stockping` |
| How many times it crashed and restarted | `systemctl show stockping -p NRestarts` |
| All StockPing units and timers at a glance | `systemctl list-units 'stockping*' --all; systemctl list-timers 'stockping*'` |

After **any** `stop`, remember the matching `start`. A stopped bot sends no
alerts, and nothing reminds you except healthchecks.io (section 8).

### Changing settings (token, timezone, healthcheck URL)

```bash
sudo nano /etc/stockping/stockping.env      # edit, then Ctrl+O, Enter, Ctrl+X
sudo systemctl restart stockping            # the bot only reads the file at start
```

### Rotating the bot token (e.g. it leaked)

1. Telegram → @BotFather → `/revoke` → pick the bot. The old token stops
   working immediately and you get a new one.
2. Put the new token in `/etc/stockping/stockping.env` and restart (above).
3. Update your laptop's `D:\stockping\.env` too, but **don't run the bot
   locally with it** (section 6.2).

---

## 4. Logs

The bot logs to the systemd journal. Times are UTC. Put
`TZ=Asia/Kuala_Lumpur` in front of any `journalctl` command to see
Malaysia time.

| Task | Command (VM) |
|---|---|
| Follow live | `journalctl -u stockping -f` |
| Last 100 lines | `journalctl -u stockping -n 100 --no-pager` |
| Since a time | `journalctl -u stockping --since "2026-09-26 09:00" --no-pager` |
| Today / since yesterday | `journalctl -u stockping --since today` / `--since yesterday` |
| In Malaysia time | `TZ=Asia/Kuala_Lumpur journalctl -u stockping --since today --no-pager` |
| Only warnings and errors | `journalctl -u stockping -p warning --since today --no-pager` |
| Search for text | `journalctl -u stockping --since today --no-pager \| grep -i "error"` |
| Since the last VM boot | `journalctl -u stockping -b --no-pager` |
| Backup job log | `journalctl -u stockping-backup -n 20 --no-pager` |
| Heartbeat job log | `journalctl -u stockping-heartbeat -n 20 --no-pager` |
| Journal disk usage | `journalctl --disk-usage` |

**Download logs to your laptop (PS):**

```powershell
sp "journalctl -u stockping --since yesterday --no-pager" > D:\stockping-log.txt
```

**What normal log lines mean:**

| Line | Meaning |
|---|---|
| `DB pool opened`, `Application started` | Bot came up cleanly |
| `Running job "evaluator_tick ..."` / `executed successfully` | The 60 s evaluator. It should appear every minute |
| `gate rejected telegram_id=... reason=unregistered` | Someone not in `workers` messaged the bot |
| `no active PIC registered — skipping ...` | No active PIC in `workers`, so no alerts can be sent. Fix: section 7.5 |
| `list telegram_id=... results=N` | A `/list` was answered with N items |

Telegram's per-request lines are deliberately not logged, because they contain
the bot token.

---

## 5. Updating the code

**PS**: build and upload a fresh bundle from the `prod` branch:

```powershell
cd D:\stockping
git switch prod                      # merge your changes into prod first
git bundle create stockping.bundle prod
scp -i $key stockping.bundle "ubuntu@${ip}:~/"
```

**VM**: install it and update:

```bash
sudo install -o stockping -g stockping -m 644 ~/stockping.bundle /var/lib/stockping/stockping.bundle
sudo bash /opt/stockping/deploy/update.sh
```

`update.sh` shows the new commits, re-syncs dependencies, reinstalls the
systemd units and restarts the bot. If the update changes `schema.sql`, it
**refuses** and explains what to do. **Never run `schema.sql` on the live
database**: its first line drops every table. Instead:

1. Take a backup: `sudo bash /opt/stockping/deploy/backup-now.sh`
2. Look at what changed: `git -C /opt/stockping diff HEAD @{u} -- schema.sql`
3. Apply the equivalent `ALTER TABLE ...` statements by hand:
   `sudo -u stockping psql -d stockping`
4. Finish: `sudo bash /opt/stockping/deploy/update.sh --schema-applied`
5. If you use the laptop DB login, re-run
   `sudo bash /opt/stockping/deploy/create-db-admin.sh` so it covers any new
   table.

**Rolling back** to the previous version (VM):

```bash
sudo -u stockping git -C /opt/stockping log --oneline -5            # find the commit to go back to
sudo -u stockping git -C /opt/stockping reset --hard <commit>
sudo -u stockping -H bash -c 'cd /opt/stockping && uv sync --frozen --no-dev'
sudo systemctl restart stockping
```

(Only safe if the rollback crosses no schema change.)

---

## 6. Debugging and fixing problems

### 6.1 First check (VM)

```bash
systemctl is-active stockping postgresql
systemctl status stockping --no-pager
journalctl -u stockping -n 50 --no-pager
```

### 6.2 Common problems

| Symptom | Likely cause | Fix |
|---|---|---|
| Bot doesn't reply, `is-active` = `inactive` | Someone stopped it | `sudo systemctl start stockping` |
| `is-active` = `activating`, log shows repeated start/crash | Crash loop | Read the traceback in `journalctl -u stockping -n 100`. Common causes are listed below |
| Log: `InvalidToken` / `Unauthorized` | Token missing, wrong or revoked | Fix `TELEGRAM_BOT_TOKEN` in the env file, then restart. Check it: see 6.4 |
| Log: `Conflict: terminated by other getUpdates request` | **Another copy is running with the same token**, usually on your laptop | Stop the other copy. Only the VM may run the production token |
| Log: `Missing required environment variable` | A line in `/etc/stockping/stockping.env` got deleted | Re-add it (template: `/opt/stockping/deploy/stockping.env.example`), then restart |
| Log: `connection ... failed` / `psycopg ... OperationalError` | Postgres is down | `sudo systemctl restart postgresql`, then `sudo systemctl restart stockping`. If Postgres won't start: `journalctl -u postgresql -n 50` (often a full disk, see 6.3) |
| Bot replies *"You're not registered"* to someone | They aren't in `workers` | PIC runs `/adduser <id> <name> worker` in Telegram |
| PIC gets no alerts | PIC never sent `/start` to the bot, or no active PIC | PIC sends `/start`. Log `no active PIC registered`: see 7.5 |
| Bot slow or VM sluggish | Out of memory | `free -h`. If swap is heavily used, `sudo reboot` |
| Everything worked, then SSH times out | VM stopped (Oracle idle reclaim, maintenance) or its network changed | Oracle console → instance state. **Start** it if stopped. See 6.6 |

### 6.3 Disk space (VM)

```bash
df -h /                                   # overall
sudo du -sh /var/backups/stockping        # backups
journalctl --disk-usage                   # logs
sudo journalctl --vacuum-size=100M        # shrink logs if needed
sudo apt-get clean                        # clear downloaded package files
```

### 6.4 Network and Telegram checks (VM)

```bash
curl -sS -o /dev/null -w '%{http_code}\n' https://api.telegram.org   # any number (e.g. 302) = reachable; an error = no internet
# Is the token valid? Prints the bot's username; the token itself is never shown or saved in history:
sudo bash -c 'set -a; . /etc/stockping/stockping.env; curl -s "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/getMe"'; echo
```

No internet: in the Oracle console, check the VCN's route table still has
`0.0.0.0/0 → Internet Gateway`, and the VM still has a public IP.

### 6.5 Database checks (VM)

```bash
sudo -u stockping psql -d stockping -c "select 1"                        # DB answers?
sudo -u stockping psql -d stockping -c "select role, name, telegram_id, is_active from workers"
systemctl status postgresql --no-pager
```

### 6.6 VM-level actions (Oracle console)

Menu → **Compute → Instances → your instance**:

| Action | When |
|---|---|
| **Start** | The instance shows *Stopped* (e.g. after an idle-reclaim notice). The bot starts by itself on boot |
| **Reboot** | The VM is unresponsive to SSH. Equivalent to `sudo reboot` on the VM |
| **Force reboot** | Reboot did nothing after a few minutes |
| **Console connection** | Emergency text console when SSH itself is broken |

The **public IP stays the same** across stop, start and reboot. It only
changes if the instance is terminated, or you remove and re-add the
ephemeral IP.

### 6.7 SSH problems (PS)

| Error | Fix |
|---|---|
| `UNPROTECTED PRIVATE KEY FILE` / `bad permissions` | `icacls $key /grant:r "${env:USERNAME}:R"; icacls $key /inheritance:r; icacls $key /remove:g "NT AUTHORITY\Authenticated Users" "BUILTIN\Users" Everyone` |
| `Permission denied (publickey)` | Wrong key file, or you used a user other than `ubuntu` |
| `Connection timed out` | VM stopped, no public IP, or the route/security rules changed (6.4, 6.6) |
| `REMOTE HOST IDENTIFICATION HAS CHANGED` | The VM was recreated at the same IP: `ssh-keygen -R <ip>`, then connect again. If you didn't recreate anything, stop and investigate first |

### 6.8 Lost the SSH key

Oracle console → instance → **Console connection** lets you add a new key
to `/home/ubuntu/.ssh/authorized_keys`. If that's too fiddly, the fallback
is to download your latest backup, create a new VM, and restore it
(`deployment.md` plus section 9.4). So keep a recent backup on your laptop.

### 6.9 OS updates and reboots (VM)

Ubuntu installs security updates automatically. Occasionally:

```bash
cat /var/run/reboot-required 2>/dev/null   # prints a message if a reboot is due
sudo apt-get update && sudo apt-get upgrade -y
sudo reboot                                 # bot, DB and timers all come back on their own (~1 min)
```

---

## 7. Database access

### 7.1 Quick SQL on the VM

```bash
sudo -u stockping psql -d stockping
```

psql basics: `\dt` lists tables, `\d items` describes a table, `\x`
toggles vertical output, and `\q` quits. Finish every statement with `;`.

### 7.2 Useful queries

```sql
-- Stock overview
SELECT code, name, current_qty, unit, reorder_threshold, is_active FROM items ORDER BY code;

-- What's low right now
SELECT code, name, current_qty, reorder_threshold FROM items
WHERE is_active AND reorder_threshold IS NOT NULL AND current_qty <= reorder_threshold ORDER BY code;

-- Last 30 ledger entries, Malaysia time
SELECT t.id, t.created_at AT TIME ZONE 'Asia/Kuala_Lumpur' AS at_myt, w.name AS who,
       t.type, t.qty, i.code, t.note
FROM transactions t JOIN items i ON i.id = t.item_id JOIN workers w ON w.id = t.worker_id
ORDER BY t.id DESC LIMIT 30;

-- One item's full history
SELECT t.created_at AT TIME ZONE 'Asia/Kuala_Lumpur' AS at_myt, w.name, t.type, t.qty, t.note
FROM transactions t JOIN items i ON i.id = t.item_id JOIN workers w ON w.id = t.worker_id
WHERE i.code = 'CUT-EM-006-4F' ORDER BY t.id;

-- Workers
SELECT id, telegram_id, name, role, is_active, created_at FROM workers ORDER BY id;

-- Unacknowledged damage/missing reports
SELECT id, type, message, escalation_count, created_at AT TIME ZONE 'Asia/Kuala_Lumpur' AS at_myt
FROM alert_events WHERE acknowledged_at IS NULL AND type IN ('damage', 'missing') ORDER BY id DESC;

-- Sanity check: stock should equal the ledger sum for every item (expect 0 rows)
SELECT i.code, i.current_qty,
       COALESCE(SUM(CASE WHEN t.type IN ('restock', 'adjustment_up') THEN t.qty
                         WHEN t.type IN ('use', 'damage', 'missing', 'adjustment_down') THEN -t.qty
                         ELSE 0 END), 0) AS ledger_sum
FROM items i LEFT JOIN transactions t ON t.item_id = i.id
GROUP BY i.id HAVING i.current_qty <> COALESCE(SUM(CASE WHEN t.type IN ('restock', 'adjustment_up') THEN t.qty
                         WHEN t.type IN ('use', 'damage', 'missing', 'adjustment_down') THEN -t.qty ELSE 0 END), 0);
```

### 7.3 From your laptop with pgAdmin 4 — one-time setup

The database is **not** open to the internet, and shouldn't be. Your laptop
reaches it through the SSH connection you already use: pgAdmin opens an
SSH tunnel to the VM and talks to Postgres through it.

**Step 1, on the VM: create your admin DB login.** It asks you to choose
a password; don't share it:

```bash
sudo bash /opt/stockping/deploy/create-db-admin.sh
```

It prints four `ok` lines (the permission self-test), then asks for the
password twice. The `stockping_admin` login can read everything and edit
most things, but it **cannot** change or delete ledger rows, or set stock
quantities directly (7.5 explains why).

**Step 2, on the laptop: install pgAdmin 4** (free, Windows installer):
<https://www.pgadmin.org/download/pgadmin-4-windows/>. On first launch it
asks you to set a *master password*. That only protects the passwords
pgAdmin saves on your laptop; it's not the DB password.

**Step 3: register the server.** In the left tree, right-click
**Servers → Register → Server…**:

| Tab | Field | Value |
|---|---|---|
| **General** | Name | `StockPing (prod)` (any label) |
| **Connection** | Host name/address | `127.0.0.1`. This is from the VM's point of view, through the tunnel. **Not** the public IP |
| | Port | `5432` |
| | Maintenance database | `stockping` |
| | Username | `stockping_admin` |
| | Password | the password from step 1. Tick *Save password?* if you like |
| **SSH Tunnel** | Use SSH tunneling | **On** |
| | Tunnel host | your VM's public IP |
| | Tunnel port | `22` |
| | Username | `ubuntu` |
| | Authentication | **Identity file** |
| | Identity file | `D:\keys\stockping-vm.key` (click the folder icon to browse) |
| | Password | leave empty (the key has no passphrase) |

Click **Save**. The server connects, and the tables are under
**StockPing (prod) → Databases → stockping → Schemas → public → Tables**.

- **Browse a table:** right-click it → *View/Edit Data → All Rows*.
- **Run SQL:** select the `stockping` database → *Tools → Query Tool*
  (or Alt+Shift+Q). Paste a query from 7.2 and press F5.
- **Edit a cell:** in *View/Edit Data*, change the cell, then **Save Data
  Changes** (F6). The blocked cases in 7.5 fail with a permission or
  trigger error. That's intended.

If it fails with *"Unable to connect to server"* or an SSH error: check you
can still `ssh -i $key "ubuntu@$ip"` from PowerShell (6.7), that the Tunnel
host is the public IP, and that the Connection host is `127.0.0.1`.

**Fallback: plain tunnel** (use this if pgAdmin's SSH tab gives trouble,
or for any other client such as a local `psql`):

```powershell
ssh -i $key -N -L 5433:localhost:5432 "ubuntu@$ip"    # leave this window open; Ctrl+C closes the tunnel
```

Then register the server in pgAdmin **without** SSH tunneling: Host
`localhost`, Port **`5433`** (your laptop's own Postgres already uses
5432), Username `stockping_admin`. With a local `psql`:
`psql -h localhost -p 5433 -U stockping_admin -d stockping`.

### 7.4 Managing data: prefer the bot

The bot validates input and keeps the ledger consistent, so use it for
everyday changes:

| Change | Use |
|---|---|
| Add a worker / PIC | `/adduser <telegram_id> <name> worker` |
| Add an item | `/additem` |
| Change a low-stock threshold | `/setthreshold` |
| Correct stock to a physical count | `/count <item> <actual_qty>`. It records an adjustment in the ledger |
| Restock / usage | `/restock`, `/use` |

### 7.5 Managing data with SQL (allowed and safe)

Things the bot has no command for yet. Run them in pgAdmin's Query Tool or
in psql on the VM:

```sql
-- Deactivate a worker (they're blocked from the bot; their history stays)
UPDATE workers SET is_active = false WHERE telegram_id = 123456789;

-- Reactivate
UPDATE workers SET is_active = true WHERE telegram_id = 123456789;

-- Hand the PIC role to someone else (only one active PIC is allowed at a time)
BEGIN;
UPDATE workers SET is_active = false WHERE role = 'pic' AND is_active;
INSERT INTO workers (telegram_id, name, role) VALUES (987654321, 'New PIC Name', 'pic')
  ON CONFLICT (telegram_id) DO UPDATE SET role = 'pic', is_active = true;
COMMIT;
-- (then the new PIC sends /start to the bot)

-- Retire an item (soft delete: hidden from /list and search, history kept)
UPDATE items SET is_active = false WHERE code = 'CUT-TAP-M06';

-- Rename an item or fix its unit
UPDATE items SET name = 'New name', unit = 'box' WHERE code = 'CUT-TAP-M06';

-- Set search aliases (words workers might type when searching)
UPDATE items SET aliases = ARRAY['6mm end mill', 'em6'] WHERE code = 'CUT-EM-006-4F';
```

**Blocked on purpose.** The `stockping_admin` login, the triggers, or both
refuse these:

- `UPDATE` / `DELETE` on `transactions`: it's an append-only ledger.
  Fix a mistake by recording the opposite movement (`/count` does this
  for you).
- Setting `items.current_qty` directly: stock only changes through ledger
  rows.
- Deleting an item or worker that has history: foreign keys refuse. Retire
  it instead (above).
- **Never** run `schema.sql`, `DROP` or `TRUNCATE` on production.

---

## 8. Monitoring (healthchecks.io)

Not set up yet? Follow [`deployment.md`](deployment.md) step 8. It takes
about 5 minutes. After that you get an email or Telegram message whenever
the bot is stopped, Postgres is down, or the whole VM is unreachable.

Manual test (VM):
`sudo systemctl start stockping-heartbeat && journalctl -u stockping-heartbeat -n 5 --no-pager`

---

## 9. Backups

### 9.1 Status (VM)

```bash
systemctl list-timers stockping-backup        # next and last run
ls -lh /var/backups/stockping                 # what's there
journalctl -u stockping-backup -n 10 --no-pager
```

### 9.2 Back up right now (VM)

```bash
sudo bash /opt/stockping/deploy/backup-now.sh
```

### 9.3 Copy backups to your laptop (PS)

One-time, on the VM (then log out and back in): `sudo usermod -aG stockping ubuntu`

```powershell
mkdir D:\stockping-backups -Force
scp -i $key "ubuntu@${ip}:/var/backups/stockping/*.dump" D:\stockping-backups\
```

Do this regularly, e.g. weekly. The VM keeps only 14 days, and it can't
protect against losing the VM itself.

### 9.4 Restore (VM)

**This replaces the current data with the backup's.** Take a fresh backup
first (9.2) so you can undo it.

```bash
sudo systemctl stop stockping
sudo -u stockping pg_restore --clean --if-exists --no-owner -d stockping /var/backups/stockping/stockping-<stamp>.dump
sudo systemctl start stockping
```

To restore a copy from your laptop, first upload it
(`scp -i $key D:\stockping-backups\<file>.dump "ubuntu@${ip}:~/"`), then on
the VM run `sudo install -o stockping -m 644 ~/<file>.dump /var/backups/stockping/`
before the commands above.

---

## 10. Shutting down and cleaning up

Pick the level you need. **Always download a final backup first (9.2 +
9.3)**. Levels 2 and 3 can't be undone.

### Level 1: pause the bot (keeps everything; fully reversible)

```bash
sudo systemctl disable --now stockping stockping-heartbeat.timer
# daily backups keep running; also stop them with: sudo systemctl disable --now stockping-backup.timer
# resume later:  sudo systemctl enable --now stockping stockping-heartbeat.timer stockping-backup.timer
```

Pause the healthchecks.io check too, or it will report the bot as down.

### Level 2: remove StockPing from the VM (keeps the VM)

```bash
sudo systemctl disable --now stockping stockping-backup.timer stockping-heartbeat.timer
sudo rm -f /etc/systemd/system/stockping*.service /etc/systemd/system/stockping*.timer
sudo systemctl daemon-reload
cd /
sudo -u postgres dropdb stockping                     # deletes ALL data
sudo -u postgres dropuser --if-exists stockping_admin
sudo -u postgres dropuser stockping
sudo rm -rf /opt/stockping /etc/stockping /var/backups/stockping
sudo userdel -r stockping                             # also removes /var/lib/stockping
sudo rm -f /etc/systemd/journald.conf.d/stockping.conf
# optional, remove Postgres entirely:
# sudo apt-get purge -y 'postgresql*' && sudo rm -rf /var/lib/postgresql /etc/postgresql
```

### Level 3: delete the VM and all cloud resources (Oracle console)

1. **Compute → Instances** → your instance → **Actions (⋮) → Terminate** →
   tick **Permanently delete the attached boot volume** → Terminate.
2. **Networking → Virtual cloud networks** → `stockping-vcn` → **Delete**.
   The console deletes its subnet, route table, security list and internet
   gateway with it.
3. Check nothing is left: **Storage → Block Storage → Boot volumes** and
   **Boot volume backups** should be empty. **Networking → IP management →
   Reserved public IPs** should be empty.
4. **Billing & Cost Management → Budgets**: delete the budget if you made
   one.
5. Optional: close the Oracle account. With nothing running it costs
   nothing, so you can also just leave it. Closing is done from the
   console's account or subscription pages, or through Oracle support.

### Level 4: retire the Telegram bot and local leftovers

- Telegram → @BotFather → `/revoke` (kills the token) or `/deletebot`
  (removes the bot entirely).
- healthchecks.io → delete the `stockping` check.
- **PS**: remove local files you no longer need:

```powershell
Remove-Item D:\stockping\stockping.bundle -ErrorAction SilentlyContinue
Remove-Item D:\stockping-migration -Recurse -ErrorAction SilentlyContinue
ssh-keygen -R $ip                         # forget the VM's host key
Remove-Item D:\keys\stockping-vm.key      # only once the VM is terminated
```

Keep `D:\stockping-backups` if you might ever want the data again.
