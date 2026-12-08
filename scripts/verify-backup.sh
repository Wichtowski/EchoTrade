#!/usr/bin/env sh
set -eu

archive=${1:?Usage: verify-backup.sh BACKUP.dump}
: "${ECHO_RESTORE_DATABASE_URL:?Set ECHO_RESTORE_DATABASE_URL to an isolated PostgreSQL database}"

pg_restore --clean --if-exists --no-owner --dbname="$ECHO_RESTORE_DATABASE_URL" "$archive"
psql "$ECHO_RESTORE_DATABASE_URL" -v ON_ERROR_STOP=1 -c "SELECT 1;"
