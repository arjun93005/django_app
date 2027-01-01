#!/bin/sh
# Database backups (the `backup` service in docker-compose.yml).
#
#   docker compose exec backup sh /backup.sh now              make one now
#   docker compose exec backup sh /backup.sh list             show what there is
#   docker compose exec backup sh /backup.sh restore FILE     go back to one (docs/deployment.md)
#
# A dump only gets its final name after it was restored into a scratch database, so
# every file called pricelens-*.dump is known to work.
set -eu
umask 077
export PGOPTIONS="-c client_min_messages=warning"   # no "does not exist, skipping"
cd /backups

DB=${PGDATABASE:?}
EVERY_MINUTES=$((${BACKUP_EVERY_HOURS:-24} * 60))
KEEP=${BACKUP_KEEP:-14}

log() { echo "$(date '+%F %T') $*"; }
sql() { psql -qAtX -v ON_ERROR_STOP=1 -d "${2:-postgres}" -c "$1"; }

# restore_into FILE NEW_DATABASE
restore_into() {
    sql "DROP DATABASE IF EXISTS \"$2\" WITH (FORCE)" &&
    sql "CREATE DATABASE \"$2\"" &&
    pg_restore --exit-on-error --no-owner -d "$2" "$1"
}

backup() {
    name="pricelens-$(date '+%Y%m%d-%H%M%S').dump"
    rm -f ./*.partial
    pg_dump --format=custom --file "$name.partial" "$DB" || return 1
    restore_into "$name.partial" "${DB}_backup_test" || return 1
    products=$(sql "SELECT count(*) FROM catalog_product" "${DB}_backup_test") || return 1
    prices=$(sql "SELECT count(*) FROM catalog_pricepoint" "${DB}_backup_test") || return 1
    sql "DROP DATABASE \"${DB}_backup_test\" WITH (FORCE)" || return 1
    # The folder belongs to you on the host; so should the files in it.
    chown "$(stat -c %u:%g .)" "$name.partial" || return 1
    mv "$name.partial" "$name" || return 1
    log "backup ok: $name, $(du -h "$name" | cut -f1), restored and checked: $products products, $prices prices"
    # By number, not by age: a computer that was off for a month keeps its backups.
    ls -1t pricelens-*.dump | tail -n "+$((KEEP + 1))" | while read -r old; do rm -f "$old" && log "removed old $old"; done
}

case "${1:-loop}" in
loop)
    trap 'exit 0' TERM INT
    log "one backup every ${BACKUP_EVERY_HOURS:-24} h, keeping $KEEP"
    while :; do
        pause=60
        if [ -z "$(find . -name 'pricelens-*.dump' -mmin "-$EVERY_MINUTES")" ]; then
            backup || { log "ERROR backup failed, trying again in 10 minutes"; pause=600; }
        fi
        sleep "$pause" &
        wait $!
    done
    ;;
now) backup || { log "ERROR backup failed"; exit 1; } ;;
list) ls -lht pricelens-*.dump ;;
restore)
    file=${2:?which file? see: list}
    [ -f "$file" ] || { echo "no such backup: $file"; exit 1; }
    # Build the new database first and swap at the end: if anything fails, nothing changed.
    restore_into "$file" "${DB}_new"
    old="${DB}_before_$(date '+%Y%m%d_%H%M%S')"
    sql "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname IN ('$DB', '${DB}_new')" >/dev/null
    # One transaction, so the app never finds no database at all.
    sql "BEGIN; ALTER DATABASE \"$DB\" RENAME TO \"$old\"; ALTER DATABASE \"${DB}_new\" RENAME TO \"$DB\"; COMMIT"
    log "restored $file. The database from before is kept as $old"
    ;;
*) echo "usage: backup.sh [now|list|restore FILE]"; exit 2 ;;
esac
