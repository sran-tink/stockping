#!/usr/bin/env bash
# Pull the latest `prod` branch, re-sync dependencies, refresh the systemd
# units and restart the bot.
#
#   sudo bash /opt/stockping/deploy/update.sh
#
# Never touches the database schema. If schema.sql changed in the pulled
# commits, it stops before restarting and tells you to apply the matching
# ALTERs by hand first.

set -euo pipefail

APP_DIR=/opt/stockping
APP_USER=stockping

die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
as_app() { sudo -u "$APP_USER" -H "$@"; }

[[ $EUID -eq 0 ]] || die "run as root: sudo bash $0"
cd "$APP_DIR"

old_head=$(as_app git rev-parse HEAD)
as_app git pull --ff-only
new_head=$(as_app git rev-parse HEAD)

if [[ $old_head == "$new_head" ]]; then
    echo "Already up to date ($new_head)."
else
    echo "Updated ${old_head:0:7} -> ${new_head:0:7}:"
    as_app git log --oneline "$old_head..$new_head"
fi

as_app /usr/local/bin/uv sync --frozen --no-dev

install -m 0644 deploy/systemd/*.service deploy/systemd/*.timer /etc/systemd/system/
systemctl daemon-reload

if ! as_app git diff --quiet "$old_head" "$new_head" -- schema.sql; then
    cat <<EOF

────────────────────────────────────────────────────────────────────────
schema.sql CHANGED in this update. The bot has NOT been restarted.

Do NOT run schema.sql itself (it drops every table). Apply the matching
non-destructive ALTER statements to the live DB first:

  git -C $APP_DIR diff ${old_head:0:7} ${new_head:0:7} -- schema.sql
  sudo bash $APP_DIR/deploy/backup-now.sh     # snapshot before altering
  sudo -u $APP_USER psql -d stockping         # run your ALTERs

then:  sudo systemctl restart stockping
────────────────────────────────────────────────────────────────────────
EOF
    exit 1
fi

systemctl restart stockping.service
sleep 5
systemctl --no-pager status stockping.service
