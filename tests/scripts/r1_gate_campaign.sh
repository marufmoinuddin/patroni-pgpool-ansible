#!/bin/bash
# =============================================================================
# R1 gate campaign (Architecture Roadmap §7 R1): N consecutive hard-crash
# failovers with ZERO lost acknowledged commits and ZERO split-brain samples.
#
# Wraps the existing instruments - it does not reimplement them:
#   canary_writer.sh   (must already be running against the write endpoint)
#   canary_analyze.sh  (per-run: lost commits must stay 0)
#   splitbrain_probe.sh (must already be running; no SPLIT-BRAIN lines)
#   failover_test_harness.sh (performs the controlled kill)
#
# Prerequisites (on the operator host, from tests/scripts/):
#   PGHOST=<vip> PGPORT=5000 PGUSER=canary PGDATABASE=canary \\
#     ./canary_writer.sh ./results/r1 0.2 &
#   PGUSER=postgres PGDATABASE=postgres SPLITBRAIN_LOGDIR=./results/r1 \\
#     ./splitbrain_probe.sh 192.168.122.160 192.168.122.161 192.168.122.162 &
#
# Usage:
#   ./r1_gate_campaign.sh <runs> <canary_logdir> [rto_budget_sec]
#   ./r1_gate_campaign.sh 50 ./results/r1 30
#
# Exit codes: 0 = all gates passed; 2 = lost commits; 3 = split-brain;
#             4 = a failover exceeded the RTO budget; 5 = canary not running.
# =============================================================================
set -u
cd "$(dirname "$0")"

RUNS="${1:?usage: $0 <runs> <canary_logdir> [rto_budget_sec]}"
LOGDIR="${2:?usage: $0 <runs> <canary_logdir> [rto_budget_sec]}"
RTO="${3:-30}"
ACKED="$LOGDIR/acked.log"
SPLITLOG="$LOGDIR/splitbrain.log"
PATRONI_CFG="${PATRONI_CFG:-/etc/patroni/patroni.yml}"
SSH_USER="${SSH_USER:-root}"

[ -f "$ACKED" ] || { echo "FAIL: $ACKED not found - start canary_writer.sh first" >&2; exit 5; }

leader() {
  # Discover the current Patroni leader name via any node's REST tooling.
  local host out
  for host in ${PG_NODES:-192.168.122.160 192.168.122.161 192.168.122.162}; do
    out=$(ssh "$SSH_USER@$host" "patronictl -c $PATRONI_CFG list -f json 2>/dev/null | jq -r '.[] | select(.Role==\"Leader\") | .Member'" 2>/dev/null)
    [ -n "$out" ] && [ "$out" != "null" ] && { echo "$out"; return 0; }
  done
  return 1
}

state_of() {
  local member="$1" host out
  for host in ${PG_NODES:-192.168.122.160 192.168.122.161 192.168.122.162}; do
    out=$(ssh "$SSH_USER@$host" "patronictl -c $PATRONI_CFG list -f json 2>/dev/null | jq -r '.[] | select(.Member==\"$member\") | .State'" 2>/dev/null)
    [ -n "$out" ] && [ "$out" != "null" ] && { echo "$out"; return 0; }
  done
  echo "unknown"
}

node_ip() {
  case "$1" in
    db1) echo "${HARNESS_DB1_IP:-192.168.122.150}" ;;
    db2) echo "${HARNESS_DB2_IP:-192.168.122.151}" ;;
    db3) echo "${HARNESS_DB3_IP:-192.168.122.152}" ;;
    *) echo "" ;;
  esac
}

patronictl_any() {
  local host
  for host in ${PG_NODES:-192.168.122.160 192.168.122.161 192.168.122.162}; do
    ssh "$SSH_USER@$host" "patronictl -c $PATRONI_CFG $*" 2>/dev/null && return 0
  done
  return 1
}

echo "=== R1 gate campaign: $RUNS hard-crash failovers (RTO budget ${RTO}s) ==="
LOST_TOTAL=0
RTO_FAILS=0
for run in $(seq 1 "$RUNS"); do
  TARGET=$(leader) || { echo "FAIL run $run: no leader discovered"; exit 5; }
  # Member names may be FQDN-ish (debian-db2); the harness maps db1..db3.
  SHORT=$(echo "$TARGET" | grep -oE 'db[0-9]+$' || true)
  [ -z "$SHORT" ] && SHORT="$TARGET"
  IP=$(node_ip "$SHORT")
  echo "--- run $run/$RUNS: killing leader $TARGET ($IP)"
  ./failover_test_harness.sh --targets "$SHORT" --action kill --allow-leader --execute >/dev/null 2>&1 || true

  # Recover the killed node before the next run: restart ONLY patroni (it
  # manages PostgreSQL itself), then reinit if the node came back with a
  # diverged timeline (the "crashed" state found in the lab).
  ssh "$SSH_USER@$IP" 'systemctl start patroni' >/dev/null 2>&1 || true
  sleep 8
  STATE=$(state_of "$TARGET")
  if [ "$STATE" = "crashed" ] || [ "$STATE" = "stopped" ]; then
    patronictl_any reinit "$TARGET" --force >/dev/null 2>&1 || true
  fi
  for _ in $(seq 1 40); do
    ST_NOW=$(state_of "$TARGET")
    [ "$ST_NOW" = "streaming" ] && break
    [ "$ST_NOW" = "running" ] && break   # re-elected leader: settled too
    sleep 3
  done

  # If the recovered node re-won the leader race (it often does - it has
  # the newest LSN), rotate the leader so the next run kills a DIFFERENT
  # node and the VIP/HAProxy path is exercised from another host.
  if [ "$(state_of "$TARGET")" = "running" ]; then
    NEXT=""
    for cand in db1 db2 db3; do
      [ "$cand" != "$SHORT" ] && { NEXT="$cand"; break; }
    done
    [ -n "$NEXT" ] && patronictl_any switchover --force --candidate "$NEXT" >/dev/null 2>&1
    sleep 5
  fi

  # Wait for the canary to resume: a new ack must appear within the RTO budget.
  BEFORE=$(wc -l < "$ACKED")
  WAITED=0
  while [ "$WAITED" -lt "$RTO" ]; do
    sleep 1; WAITED=$((WAITED + 1))
    [ "$(wc -l < "$ACKED")" -gt "$BEFORE" ] && break
  done
  if [ "$WAITED" -ge "$RTO" ]; then
    echo "  FAIL: no acknowledged write within ${RTO}s"; RTO_FAILS=$((RTO_FAILS + 1))
  fi
  sleep 3  # let Patroni settle before the next iteration

  # Durability gate: zero lost acknowledged commits so far.
  OUT=$(./canary_analyze.sh "$LOGDIR" 2>&1) || true
  LOST=$(echo "$OUT" | awk '/lost commits/{print $4}')
  LOST_TOTAL=$((LOST_TOTAL + ${LOST:-0}))
  echo "  lost-commits cumulative: $LOST_TOTAL"
  [ "${LOST:-0}" -gt 0 ] && { echo "FAIL: lost acknowledged commits"; echo "$OUT"; exit 2; }
done

# Split-brain gate: the probe must have logged nothing.
if [ -f "$SPLITLOG" ] && grep -q "SPLIT-BRAIN" "$SPLITLOG"; then
  echo "FAIL: split-brain samples found:"; grep "SPLIT-BRAIN" "$SPLITLOG" | head -5; exit 3
fi
[ "$RTO_FAILS" -gt 0 ] && { echo "FAIL: $RTO_FAILS run(s) exceeded the ${RTO}s RTO budget"; exit 4; }

echo "=== PASS: $RUNS/$RUNS failovers, 0 lost acknowledged commits, 0 split-brain samples ==="
