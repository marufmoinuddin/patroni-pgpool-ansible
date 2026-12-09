#!/bin/bash
# =============================================================================
# Split-brain probe (Telco-Grade plan, Phase 7 / §9)
#
# Once a second, connects DIRECTLY to every DB node (bypassing pgpool/VIP/LB)
# and checks pg_is_in_recovery(). More than one node answering 'f' (writable)
# at the same moment means two writable nodes - a split brain. Every sample
# with >1 writable node is logged; the exit code is non-zero if any occurred.
#
# Usage:
#   PGUSER=postgres PGDATABASE=postgres \
#   SPLITBRAIN_LOGDIR=. ./splitbrain_probe.sh 192.168.122.150 192.168.122.151 192.168.122.152
#
# Run alongside canary_writer.sh during every chaos test (plan Phase 8).
# =============================================================================
set -u

[ $# -ge 1 ] || { echo "usage: $0 db_node_ip... (logdir via SPLITBRAIN_LOGDIR)" >&2; exit 1; }
NODES=("$@")
LOGDIR="${SPLITBRAIN_LOGDIR:-.}"
LOG="$LOGDIR/splitbrain.log"

mkdir -p "$LOGDIR"
echo "$(date -Is) split-brain probe started: ${NODES[*]}" >> "$LOG"

SPLIT=0
cleanup() {
  echo "$(date -Is) probe stopped, split_brain_samples=$SPLIT" >> "$LOG"
  if [ "$SPLIT" -eq 0 ]; then exit 0; else exit 2; fi
}
trap cleanup INT TERM

while true; do
  WRITABLE=()
  for n in "${NODES[@]}"; do
    # 2s connect timeout: an unreachable node is not evidence of split brain.
    R=$(PGHOST="$n" PGPORT="${PGPORT:-5432}" PGCONNECT_TIMEOUT=2 \
        psql -qAt -c 'SELECT pg_is_in_recovery()' 2>/dev/null)
    [ "$R" = "f" ] && WRITABLE+=("$n")
  done
  if [ "${#WRITABLE[@]}" -gt 1 ]; then
    SPLIT=1
    echo "$(date -Is) SPLIT-BRAIN: ${#WRITABLE[@]} writable nodes: ${WRITABLE[*]}" >> "$LOG"
  fi
  sleep 1
done
