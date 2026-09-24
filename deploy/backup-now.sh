#!/usr/bin/env bash
# Take a backup right now, with the same script and environment the daily
# timer uses. Handy before hand-applying schema ALTERs or restoring.
#
#   sudo bash /opt/stockping/deploy/backup-now.sh

set -euo pipefail
[[ $EUID -eq 0 ]] || { echo "run as root: sudo bash $0" >&2; exit 1; }

systemctl start stockping-backup.service
journalctl -u stockping-backup.service -n 5 --no-pager
ls -lh /var/backups/stockping | tail -n 5
