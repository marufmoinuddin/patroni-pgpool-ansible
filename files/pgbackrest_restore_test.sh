#!/bin/bash
# Prove that pgBackRest backups are intact and restorable.
#
# MODE=verify   (run on the BACKUP/repository host, needs no PostgreSQL install)
#   pgbackrest verify: checks repository checksums and the WAL archive.
# MODE=restore  (run on a PG node that is a REPLICA; default)
#   1. restore the latest backup into a scratch directory
#   2. start it on a private socket (no TCP, 128MB shared_buffers, no hot standby)
#   3. SELECT 1, then stop and delete the scratch directory (always, via trap)
#   The restore cannot run on the repository host: its pgbackrest.conf lists the
#   PG nodes as remote pgN-host entries and it has no PostgreSQL binaries.
#   On the primary the script exits 0 without doing anything, to keep load off it.
#   It also refuses to start when the filesystem lacks room for a second copy.
#
# Run as the postgres user. A non-zero exit fails the systemd unit, so
# `systemctl --failed` and the journal show it.
# Deployed by playbooks/05_Configure_Pgbackrest.yml or by hand
# (docs/deployment/manual.md, Phase 5b).
#
# Environment:
#   STANZA        required: pgBackRest stanza name (the Patroni scope)
#   MODE          verify | restore (default restore)
#   PG_BIN        required for MODE=restore: dir holding pg_ctl and psql
#   SCRATCH_ROOT  where the scratch copy goes (default /var/tmp)
set -euo pipefail

: "${STANZA:?STANZA is required}"
MODE="${MODE:-restore}"
SCRATCH_ROOT="${SCRATCH_ROOT:-/var/tmp}"

log() { printf '%s restore-test: %s\n' "$(date -u +%FT%TZ)" "$*"; }

if [ "${MODE}" = "verify" ]; then
    log "verifying repository for stanza ${STANZA}"
    pgbackrest --stanza="${STANZA}" verify
    log "OK: repository verified"
    exit 0
fi
[ "${MODE}" = "restore" ] || { log "unknown MODE ${MODE}"; exit 2; }
: "${PG_BIN:?PG_BIN is required for MODE=restore}"

in_recovery="$("${PG_BIN}/psql" -X -At -d postgres -c 'select pg_is_in_recovery()' 2>/dev/null || true)"
if [ "${in_recovery}" != "t" ]; then
    log "skipped: this node is not a running replica (in_recovery='${in_recovery}')"
    exit 0
fi

need_kb=$(( $("${PG_BIN}/psql" -X -At -d postgres -c 'select (coalesce(sum(pg_database_size(datname)),0)/1024)::bigint from pg_database') * 12 / 10 ))
have_kb="$(df -Pk "${SCRATCH_ROOT}" | awk 'NR==2 {print $4}')"
if [ "${have_kb}" -lt "${need_kb}" ]; then
    log "FAILED: ${SCRATCH_ROOT} has ${have_kb} KiB free, a restore needs about ${need_kb} KiB"
    exit 1
fi

SCRATCH="$(mktemp -d "${SCRATCH_ROOT}/pgbr-restore-test.XXXXXX")"
DATA="${SCRATCH}/pgdata"

cleanup() {
    if [ -d "${DATA}" ]; then
        "${PG_BIN}/pg_ctl" -D "${DATA}" -m immediate stop >/dev/null 2>&1 || true
    fi
    rm -rf "${SCRATCH}"
}
trap cleanup EXIT

log "restoring the latest backup into ${DATA}"
pgbackrest --stanza="${STANZA}" --pg1-path="${DATA}" \
    --type=immediate --target-action=promote restore

log "starting the restored copy on a private socket"
"${PG_BIN}/pg_ctl" -D "${DATA}" -w -t 300 \
    -o "-c listen_addresses='' -c unix_socket_directories='${SCRATCH}' -c port=5499 -c archive_mode=off -c synchronous_standby_names='' -c hot_standby=off -c shared_buffers=128MB -c huge_pages=off" \
    start

# With --type=immediate the copy replays to consistency and then promotes itself; until
# that finishes it refuses connections, so retry instead of failing on the first try.
answer=""
for _ in $(seq 1 60); do
    answer="$("${PG_BIN}/psql" -X -At -h "${SCRATCH}" -p 5499 -d postgres -c 'select 1' 2>/dev/null || true)"
    [ "${answer}" = "1" ] && break
    sleep 2
done
if [ "${answer}" != "1" ]; then
    log "FAILED: restored instance answered '${answer}' instead of 1"
    exit 1
fi

"${PG_BIN}/pg_ctl" -D "${DATA}" -m fast stop >/dev/null
log "OK: latest backup restored, started and answered a query"
