#!/usr/bin/env sh
set -eu

: "${ECHO_DATABASE_URL:?Set ECHO_DATABASE_URL to a PostgreSQL connection URL}"
: "${ECHO_BACKUP_DIR:=./backups}"
: "${ECHO_BACKUP_RETENTION_DAYS:=30}"

mkdir -p "$ECHO_BACKUP_DIR"
timestamp=$(date -u +"%Y%m%dT%H%M%SZ")
archive="$ECHO_BACKUP_DIR/echotrade-$timestamp.dump"

pg_dump --format=custom --no-owner --dbname="$ECHO_DATABASE_URL" --file="$archive"
chmod 600 "$archive"
find "$ECHO_BACKUP_DIR" -type f -name "echotrade-*.dump" -mtime "+$ECHO_BACKUP_RETENTION_DAYS" -delete

echo "$archive"
