#!/usr/bin/env bash
# Backs up Superset's metadata database: dashboards, charts, users, saved connections.
# The data the charts show lives in the BI database and is not part of this.
#
#   backup.sh once    one backup now
#   backup.sh loop    one backup now, then one every BACKUP_INTERVAL_HOURS (default 24)
#
# Each backup is /backups/superset-<UTC time>.dump in pg_dump's custom format. After a
# successful backup, dumps older than BACKUP_KEEP_DAYS (default 14) are deleted.
# The connection comes from the usual PGHOST, PGDATABASE, PGUSER and PGPASSWORD variables.
#
# With LOG_KEEP_DAYS set (for example 90), rows of Superset's action log older than that are
# deleted after each successful backup. Superset adds a row for every page view and never
# removes one. Without the variable nothing is deleted.
#
# Restore (stop Superset first):
#   pg_restore --clean --if-exists --no-owner -d "$PGDATABASE" /backups/superset-<time>.dump
set -euo pipefail

dir=/backups
keep_days=${BACKUP_KEEP_DAYS:-14}
interval_hours=${BACKUP_INTERVAL_HOURS:-24}
log_keep_days=${LOG_KEEP_DAYS:-0}

trim_action_log() {
  local removed
  if ! [[ "$log_keep_days" =~ ^[0-9]+$ ]]; then
    echo "backup: LOG_KEEP_DAYS must be a number of days, the action log was left alone" >&2
    return 0
  fi
  [ "$log_keep_days" -gt 0 ] || return 0
  removed=$(psql -AtXq -v ON_ERROR_STOP=1 -c "WITH gone AS (DELETE FROM logs WHERE dttm < now() - interval '$log_keep_days days' RETURNING 1) SELECT count(*) FROM gone") || {
    echo "backup: could not trim the action log (before the first start the table is not there yet)" >&2
    return 0
  }
  echo "backup: removed $removed action log rows older than $log_keep_days days"
}

backup_once() {
  local file
  file="$dir/superset-$(date -u +%Y%m%d-%H%M%S).dump"
  rm -f "$dir"/*.part
  # Each step returns on failure by itself: "set -e" does not apply inside "backup_once || ...".
  pg_dump --format=custom --no-owner --file="$file.part" || return 1
  # Only a dump that pg_restore can read counts as a backup.
  pg_restore --list "$file.part" > /dev/null || return 1
  mv "$file.part" "$file" || return 1
  echo "backup: wrote $file ($(du -h "$file" | cut -f1))"
  find "$dir" -maxdepth 1 -name 'superset-*.dump' -mtime "+$keep_days" -print -delete | sed 's/^/backup: removed /'
  trim_action_log
}

case "${1:-loop}" in
  once)
    backup_once
    ;;
  loop)
    trap 'exit 0' TERM INT
    while true; do
      backup_once || echo "backup: FAILED, trying again in ${interval_hours} h" >&2
      sleep "$(( interval_hours * 3600 ))" &
      wait $!
    done
    ;;
  *)
    echo "usage: backup.sh once|loop" >&2
    exit 2
    ;;
esac
