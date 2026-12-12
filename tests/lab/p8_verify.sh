#!/usr/bin/env bash
# Lab verification for the autotune work. Run from the repo root on the control
# host AFTER a deploy. Read-only: it only runs SHOW, selects and the drift script.
#
# Usage: tests/lab/p8_verify.sh <derived.json> <pg-node-host> [<pg-node-host> ...]
#
# Exit status: 0 = every derived value matches, nothing pending a restart, no drift;
# 1 = at least one mismatch (each is printed).
# shellcheck disable=SC2029  # expanding $name on the client side is intended
set -u
derived=${1:?derived.json path}; shift
[ $# -ge 1 ] || { echo "give at least one PG node"; exit 2; }
fail=0
# SSH_USER defaults to root (the lab inventory user). One shared connection per host keeps
# sshd from refusing the many short sessions this script would otherwise open.
SSH_USER=${SSH_USER:-root}
ssh() {
  command ssh -o BatchMode=yes -o LogLevel=ERROR -o ControlMaster=auto -o ControlPersist=60 \
    -o "ControlPath=${TMPDIR:-/tmp}/p8v-%C" "$@"
}

# derived key -> live setting name; "mb" keys are compared in MB, others as numbers.
checks="max_connections:max_connections:n
max_worker_processes:max_worker_processes:n
max_parallel_workers:max_parallel_workers:n
autovacuum_max_workers:autovacuum_max_workers:n
shared_buffers_mb:shared_buffers:mb
work_mem_mb:work_mem:mb
maintenance_work_mem_mb:maintenance_work_mem:mb
effective_cache_size_mb:effective_cache_size:mb
random_page_cost:random_page_cost:n
effective_io_concurrency:effective_io_concurrency:n"

want() { python3 -c "import json; print(json.load(open('$derived'))['pg_auto']['postgresql']['$1'])"; }

for h in "$@"; do
  echo "== $h"
  while IFS=: read -r dkey live kind; do
    exp=$(want "$dkey")
    if [ "$kind" = mb ]; then
      got=$(ssh -n "$SSH_USER@$h" "sudo -u postgres psql -Atc \"select pg_size_bytes(current_setting('$live'))/1024/1024\"")
    else
      got=$(ssh -n "$SSH_USER@$h" "sudo -u postgres psql -Atc \"show $live\"")
    fi
    if python3 -c "import sys; sys.exit(0 if abs(float('$exp') - float('${got:-nan}')) < 1e-9 else 1)" 2>/dev/null; then
      echo "  ok    $live = $got"
    else
      echo "  FAIL  $live derived=$exp live=${got:-unreadable}"; fail=1
    fi
  done <<<"$checks"
  pend=$(ssh -n "$SSH_USER@$h" "sudo -u postgres psql -Atc 'select count(*) from pg_settings where pending_restart'")
  if [ "$pend" = 0 ]; then echo "  ok    pending_restart = 0"; else echo "  FAIL  pending_restart = ${pend:-unreadable}"; fail=1; fi
  ssh -n "$SSH_USER@$h" "grep -iE '^(HugePages_Total|HugePages_Free)' /proc/meminfo" | sed 's/^/  info  /'
  if ssh -n "$SSH_USER@$h" "sudo -u postgres /usr/local/sbin/pg_config_drift.py"; then echo "  ok    drift: none"; else echo "  FAIL  drift: see above"; fail=1; fi
done
exit $fail
