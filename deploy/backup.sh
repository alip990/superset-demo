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
# Restore (stop Superset first):
#   pg_restore --clean --if-exists --no-owner -d "$PGDATABASE" /backups/superset-<time>.dump
set -euo pipefail

dir=/backups
keep_days=${BACKUP_KEEP_DAYS:-14}
interval_hours=${BACKUP_INTERVAL_HOURS:-24}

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
