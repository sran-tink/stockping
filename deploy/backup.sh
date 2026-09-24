#!/usr/bin/env bash
# Daily pg_dump, run as the `stockping` user by stockping-backup.service.
# Writes a custom-format dump to /var/backups/stockping, prunes local copies
# older than BACKUP_RETENTION_DAYS, and copies the dump to BACKUP_GCS_BUCKET
# when that's set.
#
# Restore: see docs/deployment.md, "Restoring a backup".

set -euo pipefail

BACKUP_DIR=/var/backups/stockping
DB_NAME=stockping
RETENTION_DAYS=${BACKUP_RETENTION_DAYS:-14}

stamp=$(date -u +%Y%m%dT%H%M%SZ)
final=$BACKUP_DIR/stockping-$stamp.dump
partial=$final.partial

# Dump to a .partial name first, so a failed or interrupted dump never
# looks like a good backup.
pg_dump --format=custom --dbname="$DB_NAME" --file="$partial"
mv "$partial" "$final"
echo "Wrote $final ($(du -h "$final" | cut -f1))"

find "$BACKUP_DIR" -maxdepth 1 -name 'stockping-*.dump' -mtime +"$RETENTION_DAYS" -print -delete
find "$BACKUP_DIR" -maxdepth 1 -name '*.partial' -mmin +60 -delete

if [[ -n ${BACKUP_GCS_BUCKET:-} ]]; then
    gcloud storage cp --quiet "$final" "${BACKUP_GCS_BUCKET%/}/"
    echo "Copied to ${BACKUP_GCS_BUCKET%/}/"
fi
