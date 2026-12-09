#!/bin/bash
# =============================================================================
# Read distribution measurement (Architecture Roadmap §5 / R1 gate)
#
# Proves the R1 gate "reads observed on all 3 nodes under load" by sampling
# HAProxy's admin socket on every DB node and summing per-server response
# bytes on the pg_readonly listener (:5001, GET /read-only - all 3 nodes).
#
# Usage (from a machine with SSH access to the DB nodes):
#   SSH_USER=root ./read_distribution.sh <interval_sec> <samples> ip1 ip2 ip3
#
# Run while read traffic flows through the HAProxy read port (e.g. pgbench
# or the app simulator against :5001). A node with ~0 bytes over the whole
# window means reads are NOT being served from all 3 nodes - investigate
# before passing the R1 gate.
# =============================================================================
set -u

INTERVAL="${1:-5}"
SAMPLES="${2:-6}"
shift 2 2>/dev/null || true
NODES=("$@")
[ "${#NODES[@]}" -ge 1 ] || { echo "usage: $0 <interval_sec> <samples> node_ip..." >&2; exit 1; }
SSH_USER="${SSH_USER:-root}"

declare -A TOTALS

sample_node() {
  local node="$1"
  # HAProxy CSV stat: pxname,svname,...,bin(40),bout(41)... field indexes vary
  # by version - parse by header name instead.
  ssh "$SSH_USER@$node" \
    "echo 'show stat' | socat stdio unix-connect:/run/haproxy/admin.sock" 2>/dev/null |
  awk -F',' '
    NR==1 { for (i=1; i<=NF; i++) hdr[$i]=i; next }
    $1=="pg_readonly" && $2!="BACKEND" && $2!="FRONTEND" { print $2, $(hdr["bout"]) }
  '
}

echo "sampling ${SAMPLES}x every ${INTERVAL}s from ${#NODES[@]} node(s)..."
for s in $(seq 1 "$SAMPLES"); do
  for n in "${NODES[@]}"; do
    while read -r server bout; do
      [ -n "$server" ] || continue
      TOTALS["$server"]=$(( ${TOTALS["$server"]:-0} + ${bout:-0} ))
    done < <(sample_node "$n")
  done
  sleep "$INTERVAL"
done

echo "=== pg_readonly response bytes per backend server (all nodes summed) ==="
RC=0
for server in "${!TOTALS[@]}"; do
  printf "%-10s %14d bytes\n" "$server" "${TOTALS[$server]}"
  [ "${TOTALS[$server]}" -le 0 ] && RC=1
done
if [ "$RC" -ne 0 ]; then
  echo "FAIL: at least one backend served zero read bytes - reads are NOT distributed to all nodes"
else
  echo "PASS: every backend served read traffic"
fi
exit "$RC"
