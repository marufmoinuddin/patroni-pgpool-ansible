#!/bin/bash
# =============================================================================
# Canary writer (Telco-Grade Patroni Cluster Improvement Plan, Phase 7 / §9)
#
# Measures what clients actually experience during failover tests: every
# acknowledged INSERT is logged with a timestamp. After a test run
# canary_analyze.sh compares the log against the canary table to report
# lost acknowledged commits and the client-visible write gap.
#
# One-time setup on the cluster (run once against the write endpoint):
#   CREATE ROLE canary LOGIN PASSWORD '...';
#   CREATE DATABASE canary OWNER canary;
#   \c canary
#   CREATE TABLE canary (id bigint PRIMARY KEY, ts timestamptz DEFAULT now());
#
# Run from a SEPARATE host (not a DB node) during every test:
#   PGHOST=<vip> PGPORT=9999 PGUSER=canary PGDATABASE=canary \
#   PGSSLMODE=verify-full PGCONNECT_TIMEOUT=2 ./canary_writer.sh [logdir] [interval_sec]
#
# Stop with Ctrl-C (or SIGTERM); logs are acked.log / failed.log in the logdir.
# =============================================================================
set -u

LOGDIR="${1:-.}"
INTERVAL="${2:-0.2}"
export PGSSLMODE="${PGSSLMODE:-prefer}"
export PGCONNECT_TIMEOUT="${PGCONNECT_TIMEOUT:-2}"

mkdir -p "$LOGDIR"
ACKED="$LOGDIR/acked.log"
FAILED="$LOGDIR/failed.log"
touch "$ACKED" "$FAILED"

stop() { echo "$(date -Is) canary writer stopped at id=$i" >> "$ACKED"; exit 0; }
trap stop INT TERM

# Seed from the table. Without this the counter restarts at 0 on every
# process start, so after the first run EVERY subsequent insert is a
# duplicate-key failure - the writer looks alive (it logs to failed.log)
# while producing no evidence at all. Seen live: the host reboot killed the
# soak's writer, and on restart it failed 100% of writes because ids 1..1200
# already existed.
i=$(psql -qAt -c 'SELECT COALESCE(max(id),0) FROM canary' 2>/dev/null || echo 0)
case "$i" in ''|*[!0-9]*) i=0 ;; esac
echo "$(date -Is) canary writer started (host=$PGHOST port=$PGPORT interval=${INTERVAL}s, seeded at id=$i)"
while true; do
  i=$((i + 1))
  if printf 'INSERT INTO canary(id, ts) VALUES (%s, now());' "$i" | psql -qAt >/dev/null 2>&1; then
    echo "$i $(date +%s.%N)" >> "$ACKED"
  else
    echo "$i $(date +%s.%N)" >> "$FAILED"
  fi
  sleep "$INTERVAL"
done
