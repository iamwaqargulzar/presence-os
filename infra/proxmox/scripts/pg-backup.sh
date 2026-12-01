#!/usr/bin/env bash
# Nightly logical backup on the Data VM (cron 01:30, before the 02:30 PBS snapshot that carries it off-host).
# shortcut: nightly dump gives RPO 24 h; add WAL archiving (point-in-time recovery) before the first client's production data.
# A failure exits non-zero and writes a user.err syslog line (tag pg-backup) for alerting.
set -euo pipefail
trap 'logger -t pg-backup -p user.err "pg-backup failed at line $LINENO"' ERR
DEST=${DEST:-/var/backups/postgresql}
KEEP_DAYS=${KEEP_DAYS:-7}
stamp=$(date -u +%Y%m%dT%H%M%SZ)
umask 077
mkdir -p "$DEST"

# Read the list first: a failing psql inside `for … in $(…)` would not stop the script.
dbs=$(sudo -u postgres psql -Atc "select datname from pg_database where not datistemplate")
[ -n "$dbs" ] || { echo "pg-backup: no databases listed" >&2; false; }

sudo -u postgres pg_dumpall --globals-only > "$DEST/globals-$stamp.sql.partial"
mv "$DEST/globals-$stamp.sql.partial" "$DEST/globals-$stamp.sql"

for db in $dbs; do
  sudo -u postgres pg_dump -Fc "$db" > "$DEST/$db-$stamp.dump.partial"
  mv "$DEST/$db-$stamp.dump.partial" "$DEST/$db-$stamp.dump"
done

# A failed run leaves .partial files for inspection; they are pruned with the completed files.
find "$DEST" -type f \( -name '*.dump' -o -name '*.sql' -o -name '*.partial' \) -mtime +"$KEEP_DAYS" -delete
