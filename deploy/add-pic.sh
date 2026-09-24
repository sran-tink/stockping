#!/usr/bin/env bash
# Register the first PIC directly in the database. That's the one
# chicken-and-egg step: /adduser is PIC-only, so the first PIC can't be
# added through the bot. Every later worker (and any replacement PIC) goes
# through /adduser from Telegram.
#
#   sudo bash /opt/stockping/deploy/add-pic.sh <telegram_id> <name...>
#
# To get the telegram_id, the PIC sends /start to the bot. The
# "You're not registered" reply shows their ID.

set -euo pipefail

[[ $EUID -eq 0 ]] || { echo "run as root: sudo bash $0 <telegram_id> <name...>" >&2; exit 1; }
if [[ $# -lt 2 ]]; then
    echo "usage: sudo bash $0 <telegram_id> <name...>" >&2
    exit 2
fi

telegram_id=$1
shift
name="$*"

[[ $telegram_id =~ ^[0-9]+$ ]] || { echo "telegram_id must be numeric, got: $telegram_id" >&2; exit 2; }

# Variables go through psql's :'name' quoting (stdin, not -c, which doesn't
# interpolate), so a name containing an apostrophe can't break the INSERT.
# The single-active-PIC unique index rejects a second active PIC.
sudo -u stockping -H psql -v ON_ERROR_STOP=1 -d stockping \
    -v tid="$telegram_id" -v name="$name" <<'SQL'
INSERT INTO workers (telegram_id, name, role)
VALUES (:tid, :'name', 'pic')
RETURNING id, telegram_id, name, role;
SQL

echo "Done. The PIC should now send /start to the bot so it's allowed to DM them alerts."
