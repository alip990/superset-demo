#!/bin/bash
# CI only: after restore.sh has loaded the made-up data, give bi_reader a password that is
# not the demo one, because the production bootstrap refuses the demo password.
set -euo pipefail
psql -v ON_ERROR_STOP=1 -q -U "$POSTGRES_USER" -d postgres -v password="$BI_READER_PASSWORD" <<'SQL'
ALTER ROLE bi_reader PASSWORD :'password';
SQL
