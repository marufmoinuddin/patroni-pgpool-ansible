#!/bin/bash
# =============================================================================
# Canary analyzer (Telco-Grade plan, Phase 7 / §9)
#
# Compares the canary writer's acked.log against the canary table:
#   * lost acknowledged commits = ids in acked.log missing from the table
#     (RPO evidence - with synchronous_mode these must be ZERO in every run)
#   * client-visible write gap = largest time delta between consecutive
#     acknowledged writes (RTO evidence)
#
# Usage (same PG* environment as canary_writer.sh):
#   ./canary_analyze.sh [logdir]
# =============================================================================
set -u

LOGDIR="${1:-.}"
ACKED="$LOGDIR/acked.log"
[ -f "$ACKED" ] || { echo "no $ACKED - run canary_writer.sh first" >&2; exit 1; }

TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT

# Ids the client saw acknowledged, in order.
awk '{print $1}' "$ACKED" | sort -n > "$TMP/acked_ids"

# Ids actually present in the database.
psql -qAt -c 'SELECT id FROM canary' | sort -n > "$TMP/db_ids"

[ -f "$LOGDIR/mode.log" ] && { echo "replication mode    : $(tail -n +2 "$LOGDIR/mode.log")"; }

LOST=$(comm -23 "$TMP/acked_ids" "$TMP/db_ids" | wc -l)
TOTAL=$(wc -l < "$TMP/acked_ids")

# Largest gap between consecutive acknowledged writes (seconds).
GAP=$(awk '{ if (NR > 1 && ($2 - prev) > max) max = $2 - prev; prev = $2 } END { printf "%.3f", max }' "$ACKED")

echo "acknowledged writes : $TOTAL"
echo "lost commits        : $LOST   (must be 0 for sync-protected data)"
echo "max write gap (s)   : $GAP   (client-visible RTO contribution)"
if [ "$LOST" -gt 0 ]; then
  echo "lost ids            : $(comm -23 "$TMP/acked_ids" "$TMP/db_ids" | tr '\n' ' ')"
  exit 2
fi
