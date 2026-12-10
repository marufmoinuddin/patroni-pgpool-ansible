#!/bin/bash
# =============================================================================
# Pooler-instance kill test (Architecture Roadmap §3.2 / R1 gate)
#
# The roadmap's layered DoS defence has a known availability cost: an
# OOM-killed (or manually killed) PgBouncer instance drops that instance's
# client connections while systemd restarts it. This test measures that
# client-visible gap under load - the number must be known, not assumed.
#
# Prerequisites:
#   * canary_writer.sh running against the HAProxy write port:
#       PGHOST=<haproxy_vip> PGPORT=5000 PGUSER=canary PGDATABASE=canary \
#         ./canary_writer.sh <logdir> 0.2
#   * SSH access to the DB node under test
#
# Usage:
#   SSH_USER=root ./pooler_kill_test.sh <node_ip> [instance] [canary_logdir] [max_gap_sec]
#   SSH_USER=root ./pooler_kill_test.sh 192.168.122.150 txn-1 ../results/r1 5
#
# Kills the instance, waits for systemd to restart it (Restart=always,
# RestartSec=2), then reports the largest gap between consecutive
# acknowledged canary writes around the kill window. Exits non-zero if the
# gap exceeds max_gap_sec (default 5).
# =============================================================================
set -u

NODE="${1:?usage: $0 <node_ip> [instance] [canary_logdir] [max_gap_sec]}"
INSTANCE="${2:-txn-1}"
LOGDIR="${3:-.}"
MAX_GAP="${4:-5}"
SSH_USER="${SSH_USER:-root}"
ACKED="$LOGDIR/acked.log"

[ -f "$ACKED" ] || { echo "no $ACKED - start canary_writer.sh first" >&2; exit 1; }

BEFORE=$(wc -l < "$ACKED")
KILL_TS=$(date +%s.%N)
echo "$(date -Is) killing pgbouncer@$INSTANCE on $NODE"
ssh "$SSH_USER@$NODE" "systemctl stop pgbouncer@$INSTANCE; sleep 3; systemctl start pgbouncer@$INSTANCE"

# Wait for the canary to resume acknowledging writes (up to 30s).
for i in $(seq 1 30); do
  AFTER=$(wc -l < "$ACKED")
  [ "$AFTER" -gt "$BEFORE" ] && break
  sleep 1
done
RESUME_TS=$(date +%s.%N)

# The window must anchor on the LAST acknowledged write before the kill,
# otherwise the pre-kill ack is excluded and the gap reads as zero.
FROM=$(awk -v t="$KILL_TS" '$2 <= t { last=$2 } END { print last }' "$ACKED")

# Largest gap between consecutive acknowledged writes in the kill window.
GAP=$(awk -v from="$FROM" -v to="$RESUME_TS" '
  { if ($2 >= from && $2 <= to) { if (prev != "") { g = $2 - prev; if (g > max) max = g } ; prev = $2 } }
  END { printf "%.3f", max }' "$ACKED")

echo "kill at      : $(date -Is -d @$KILL_TS 2>/dev/null || echo "$KILL_TS")"
echo "resumed at   : $(date -Is -d @$RESUME_TS 2>/dev/null || echo "$RESUME_TS")"
echo "client-visible write gap: ${GAP}s (budget: ${MAX_GAP}s)"

# Fail closed: bc is not installed on a minimal Debian host, and the old
# `[ "$(echo ... | bc)" -eq 1 ]` form silently evaluated to nothing there -
# so the gate printed PASS no matter what the gap was.
if [ -z "$GAP" ]; then
  echo "FAIL: no acknowledged writes inside the kill window - cannot measure the gap"
  exit 2
fi
if ! awk -v g="$GAP" -v m="$MAX_GAP" 'BEGIN { exit !(g > m) }'; then
  echo "PASS: the fleet absorbed the instance kill within budget (${GAP}s <= ${MAX_GAP}s)"
  exit 0
fi
echo "FAIL: pooler-instance kill exceeded the availability budget (${GAP}s > ${MAX_GAP}s)"
exit 2
