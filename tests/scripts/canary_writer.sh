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
# Stop with Ctrl-C (or SIGTERM); logs are acked.log / failed.log / mode.log in the logdir.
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

# Record the replication mode: a "0 lost" result only says something about durability
# when the commit was synchronous. The comment keeps pgpool from routing this to a standby.
MODE="$LOGDIR/mode.log"
{
  date -Is
  psql -qAt -c "/*NO LOAD BALANCE*/ SELECT 'synchronous_commit=' || current_setting('synchronous_commit') || ' synchronous_standby_names=' || coalesce(nullif(current_setting('synchronous_standby_names'), ''), '<empty>')" 2>&1 || echo "replication mode unavailable"
} > "$MODE"

stop() { echo "$(date -Is) canary writer stopped at id=$i" >> "$ACKED"; exit 0; }
trap stop INT TERM

i=0
echo "$(date -Is) canary writer started (host=$PGHOST port=$PGPORT interval=${INTERVAL}s)"
while true; do
  i=$((i + 1))
  if printf 'INSERT INTO canary(id, ts) VALUES (%s, now());' "$i" | psql -qAt -v ON_ERROR_STOP=1 >/dev/null 2>&1; then
    echo "$i $(date +%s.%N)" >> "$ACKED"
  else
    echo "$i $(date +%s.%N)" >> "$FAILED"
  fi
  sleep "$INTERVAL"
done
