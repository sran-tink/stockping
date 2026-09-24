#!/usr/bin/env bash
# Pull the latest `prod` branch, re-sync dependencies, refresh the systemd
# units and restart the bot.
#
#   sudo bash /opt/stockping/deploy/update.sh
#   sudo bash /opt/stockping/deploy/update.sh --schema-applied
#
# Never touches the database schema. If the incoming commits change
# schema.sql, it refuses to move the checkout at all until you've applied
# the matching ALTERs by hand and re-run with --schema-applied. Because
# HEAD doesn't move, simply re-running without the flag keeps refusing.

set -euo pipefail

APP_DIR=/opt/stockping
APP_USER=stockping

die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
as_app() { sudo -u "$APP_USER" -H "$@"; }

schema_applied=false
case "${1:-}" in
    "") ;;
    --schema-applied) schema_applied=true ;;
    *) die "unknown argument: $1 (only --schema-applied is accepted)" ;;
esac

[[ $EUID -eq 0 ]] || die "run as root: sudo bash $0"
cd "$APP_DIR"

as_app git fetch --quiet
old_head=$(as_app git rev-parse HEAD)
new_head=$(as_app git rev-parse '@{u}')

if ! as_app git diff --quiet HEAD '@{u}' -- schema.sql && ! $schema_applied; then
    cat <<EOF

────────────────────────────────────────────────────────────────────────
The incoming commits CHANGE schema.sql. Nothing was updated; the bot
is still running the current version.

Do NOT run schema.sql itself (it drops every table). Instead:

  git -C $APP_DIR diff HEAD @{u} -- schema.sql   # see what changed
  sudo bash $APP_DIR/deploy/backup-now.sh         # snapshot first
  sudo -u $APP_USER psql -d stockping             # apply equivalent ALTERs

then:  sudo bash $APP_DIR/deploy/update.sh --schema-applied
────────────────────────────────────────────────────────────────────────
EOF
    exit 1
fi

as_app git merge --ff-only --quiet '@{u}'

if [[ $old_head == "$new_head" ]]; then
    echo "Already up to date (${new_head:0:7})."
else
    echo "Updated ${old_head:0:7} -> ${new_head:0:7}:"
    as_app git log --oneline "$old_head..$new_head"
fi

as_app /usr/local/bin/uv sync --frozen --no-dev

install -m 0644 deploy/systemd/*.service deploy/systemd/*.timer /etc/systemd/system/
systemctl daemon-reload

systemctl restart stockping.service
sleep 5
systemctl --no-pager status stockping.service
