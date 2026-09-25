#!/usr/bin/env bash
# One-time (and safe-to-re-run) provisioning for a Debian/Ubuntu VM.
#
#   sudo bash /opt/stockping/deploy/setup.sh
#
# Expects the repo already cloned at /opt/stockping, owned by the
# `stockping` user (docs/deployment.md step 4 does both). This script:
#   - installs Postgres, git, curl, tzdata and a 1 GB swapfile (free-tier micro VMs have 1 GB RAM)
#   - installs uv at the version this repo is developed with
#   - creates the `stockping` DB role and database (peer auth, no password)
#   - applies schema.sql ONLY if the database has no tables yet. schema.sql
#     starts with DROP TABLE ... CASCADE, so it must never run against live data.
#   - builds the venv with `uv sync --frozen --no-dev`
#   - installs /etc/stockping/stockping.env from the template if it's missing
#   - installs and enables the systemd units, and starts the bot once the
#     token is filled in
#
# Every step checks before acting, so re-running it is harmless.

set -euo pipefail

APP_DIR=/opt/stockping
APP_USER=stockping
APP_HOME=/var/lib/stockping
DB_NAME=stockping
ENV_DIR=/etc/stockping
ENV_FILE=$ENV_DIR/stockping.env
BACKUP_DIR=/var/backups/stockping
UV_VERSION=0.12.12
SWAPFILE=/swapfile

log() { printf '\n==> %s\n' "$*"; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
as_app() { sudo -u "$APP_USER" -H "$@"; }

[[ $EUID -eq 0 ]] || die "run as root: sudo bash $0"
[[ -f $APP_DIR/pyproject.toml && -f $APP_DIR/schema.sql ]] \
    || die "repo not found at $APP_DIR — clone it there first (docs/deployment.md step 4)"
# Somewhere the service user can read, so `sudo -u stockping psql` doesn't
# warn about being unable to enter root's cwd.
cd "$APP_DIR"

# ── packages ────────────────────────────────────────────────────────────
log "Installing system packages"
export DEBIAN_FRONTEND=noninteractive
apt-get update -q
apt-get install -y -q postgresql postgresql-client git curl ca-certificates tzdata sudo

# ── swap ────────────────────────────────────────────────────────────────
if [[ -z $(swapon --noheadings --show) ]]; then
    log "Creating 1 GB swapfile at $SWAPFILE"
    if [[ ! -f $SWAPFILE ]]; then
        fallocate -l 1G "$SWAPFILE" || dd if=/dev/zero of="$SWAPFILE" bs=1M count=1024
        chmod 600 "$SWAPFILE"
        mkswap "$SWAPFILE"
    fi
    swapon "$SWAPFILE"
    grep -qF "$SWAPFILE" /etc/fstab || echo "$SWAPFILE none swap sw 0 0" >> /etc/fstab
else
    log "Swap already active — skipping"
fi

# ── persistent, size-capped journal (so crash logs survive a reboot) ────
mkdir -p /var/log/journal /etc/systemd/journald.conf.d
cat > /etc/systemd/journald.conf.d/stockping.conf <<'EOF'
[Journal]
Storage=persistent
SystemMaxUse=200M
EOF
systemctl restart systemd-journald

# ── service user ────────────────────────────────────────────────────────
if ! id "$APP_USER" &>/dev/null; then
    log "Creating system user $APP_USER"
    useradd --system --create-home --home-dir "$APP_HOME" --shell /usr/sbin/nologin "$APP_USER"
fi
chown -R "$APP_USER:$APP_USER" "$APP_DIR"

# ── uv ──────────────────────────────────────────────────────────────────
if [[ ! -x /usr/local/bin/uv ]] || [[ $(/usr/local/bin/uv --version | awk '{print $2}') != "$UV_VERSION" ]]; then
    log "Installing uv $UV_VERSION to /usr/local/bin"
    curl -LsSf "https://astral.sh/uv/$UV_VERSION/install.sh" \
        | env UV_INSTALL_DIR=/usr/local/bin UV_NO_MODIFY_PATH=1 sh
fi
/usr/local/bin/uv --version

# ── Postgres role + database ────────────────────────────────────────────
log "Configuring Postgres"
systemctl enable --now postgresql
if [[ $(sudo -u postgres psql -tAc "SELECT 1 FROM pg_roles WHERE rolname = '$APP_USER'") != 1 ]]; then
    sudo -u postgres createuser "$APP_USER"
fi
if [[ $(sudo -u postgres psql -tAc "SELECT 1 FROM pg_database WHERE datname = '$DB_NAME'") != 1 ]]; then
    sudo -u postgres createdb --owner="$APP_USER" "$DB_NAME"
fi

# schema.sql is destructive (DROP TABLE ... CASCADE). Apply it only to an
# empty database. Once there's data, schema changes are hand-written,
# non-destructive ALTERs (see docs/progress.md on past schema drift).
# Capture into a variable first so a failed psql (e.g. can't connect) trips
# `set -e`, instead of reading as "tables exist".
db_is_empty=$(as_app psql -d "$DB_NAME" -tAc "SELECT to_regclass('public.workers') IS NULL")
case "$db_is_empty" in
    t)
        log "Empty database — applying schema.sql"
        as_app psql -v ON_ERROR_STOP=1 -d "$DB_NAME" -f "$APP_DIR/schema.sql"
        ;;
    f)
        log "Tables already exist — NOT applying schema.sql (it would wipe all data)"
        ;;
    *)
        die "unexpected answer checking for existing tables: '$db_is_empty'"
        ;;
esac

# ── Python env ──────────────────────────────────────────────────────────
log "Syncing Python dependencies (uv sync --frozen --no-dev)"
as_app /usr/local/bin/uv sync --frozen --no-dev

# ── env file ────────────────────────────────────────────────────────────
install -d -m 0750 -o root -g "$APP_USER" "$ENV_DIR"
if [[ ! -f $ENV_FILE ]]; then
    log "Creating $ENV_FILE from template"
    install -m 0640 -o root -g "$APP_USER" "$APP_DIR/deploy/stockping.env.example" "$ENV_FILE"
fi

# ── backups dir ─────────────────────────────────────────────────────────
install -d -m 0750 -o "$APP_USER" -g "$APP_USER" "$BACKUP_DIR"

# ── systemd units ───────────────────────────────────────────────────────
log "Installing systemd units"
install -m 0644 "$APP_DIR"/deploy/systemd/*.service "$APP_DIR"/deploy/systemd/*.timer /etc/systemd/system/
systemctl daemon-reload
systemctl enable stockping.service stockping-backup.timer stockping-heartbeat.timer
systemctl start stockping-backup.timer stockping-heartbeat.timer

if grep -qE '^TELEGRAM_BOT_TOKEN=.+' "$ENV_FILE"; then
    log "Starting stockping.service"
    systemctl restart stockping.service
    sleep 5
    systemctl --no-pager status stockping.service || true
else
    cat <<EOF

────────────────────────────────────────────────────────────────────────
Setup done, but the bot is NOT started yet: TELEGRAM_BOT_TOKEN is empty.

  sudo nano $ENV_FILE          # fill in TELEGRAM_BOT_TOKEN and SITE_TZ
  sudo systemctl restart stockping
  journalctl -u stockping -f   # watch it come up
────────────────────────────────────────────────────────────────────────
EOF
fi
