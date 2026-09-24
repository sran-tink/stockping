#!/usr/bin/env bash
# Dead-man's switch, run every 5 min by stockping-heartbeat.timer.
#
# Pings HEALTHCHECK_URL (healthchecks.io) when the bot service is running
# AND Postgres answers. Pings <url>/fail when either check fails. If the
# whole VM is down, no ping arrives at all, and healthchecks.io alerts
# after its grace period. That's the one failure the VM can't report itself.
#
# No-op when HEALTHCHECK_URL is empty.

set -uo pipefail

url=${HEALTHCHECK_URL:-}
[[ -n $url ]] || exit 0
url=${url%/}

problems=()
systemctl is-active --quiet stockping.service || problems+=("stockping.service not active")
psql -d stockping -tAc 'SELECT 1' >/dev/null 2>&1 || problems+=("postgres unreachable")

if (( ${#problems[@]} == 0 )); then
    curl -fsS -m 10 --retry 3 -o /dev/null "$url"
else
    printf '%s\n' "${problems[@]}" >&2
    curl -fsS -m 10 --retry 3 -o /dev/null --data-raw "${problems[*]}" "$url/fail"
fi
