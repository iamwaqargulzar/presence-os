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
while [[ "$DEST" == */ && "$DEST" != "/" ]]; do DEST="${DEST%/}"; done
[ ! -L "$DEST" ] || { echo "pg-backup: $DEST is a symlink" >&2; false; }
install -d -m 0700 "$DEST"  # also tightens a directory that already exists

failed=0
fail() { # message: record the failure and carry on with the next dump
  failed=1
  echo "pg-backup: $1" >&2
  logger -t pg-backup -p user.err "$1" || true
}
dump() { # file command...: the final name appears only after the command succeeded
  local out="$DEST/$1"; shift
  { "$@" > "$out.partial" && mv "$out.partial" "$out"; } || fail "dump failed: $out"
}

# Read the list first: a failing psql inside `for … in $(…)` would not stop the script.
dbs=$(sudo -u postgres psql -XAtc "select datname from pg_database where not datistemplate and datallowconn")
[ -n "$dbs" ] || { echo "pg-backup: no databases listed" >&2; false; }

dump "globals-$stamp.sql" sudo -u postgres pg_dumpall -w --globals-only

# The list is on fd 3, so sudo or pg_dump cannot swallow it from stdin.
while IFS= read -r db <&3; do
  # The name becomes a file name and a --dbname value, where "/", "=" or a leading "-" mean something else.
  if [[ "$db" =~ ^[A-Za-z0-9_][A-Za-z0-9_-]*$ ]]; then
    dump "$db-$stamp.dump" sudo -u postgres pg_dump -w -Fc --dbname="$db"
  else
    fail "database not dumped, unsupported name: $(printf %q "$db")"
  fi
done 3<<< "$dbs"

# Old backups may be the only good ones left after a failure, so nothing is pruned.
[ "$failed" = 0 ] || exit 1

# A failed run leaves .partial files for inspection; they are pruned with the completed files.
find "$DEST" -type f \( -name '*.dump' -o -name '*.sql' -o -name '*.partial' \) -mtime +"$KEEP_DAYS" -delete
