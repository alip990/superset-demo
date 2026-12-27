#!/bin/bash
# Runs once, on the first start of the backup-db container (empty volume).
#
# With backups/1may-backup.sql: restores that pg_dumpall cluster dump, skipping the `postgres`
# role lines (the role already exists, and the dump's ALTER ROLE would reset its password to
# the original, unknown one), then builds the BI layer from it with 02-bi.sql.
#
# Without it: loads synthetic-bi.sql, made-up data with the same tables and columns, so the
# demo and the CI tests run without the confidential dump.
set -euo pipefail
dump=/backups/1may-backup.sql
if [ -f "$dump" ]; then
  echo "restore: loading $dump"
  grep -vE '^(CREATE|ALTER) ROLE postgres[ ;]' "$dump" \
    | psql -v ON_ERROR_STOP=1 -q -U "$POSTGRES_USER" -d postgres
  psql -v ON_ERROR_STOP=1 -q -U "$POSTGRES_USER" -d postgres -f /backups/02-bi.sql
else
  echo "restore: $dump not found, loading the made-up demo data (synthetic-bi.sql)"
  psql -v ON_ERROR_STOP=1 -q -U "$POSTGRES_USER" -d postgres -f /backups/synthetic-bi.sql
fi
