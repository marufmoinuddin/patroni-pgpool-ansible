#!/usr/bin/env python3
"""Compare the live Patroni DCS with the derived (autotuned) configuration.

Report only: it never writes to the DCS and never restarts anything.
Exit status: 0 = no drift, 1 = drift found, 2 = the check could not run.
A non-zero status makes the systemd unit fail, so `systemctl --failed` and the
journal show it. Deployed by playbooks/06_Configure_Cluster_Health.yml (timer
pg-config-drift.timer), or by hand (docs/deployment/manual.md).

Environment (all optional):
  DERIVED_FILE   derived configuration copy   (default /etc/patroni/derived.json)
  PATRONI_CONF   Patroni config for patronictl (default /etc/patroni/patroni.yml)
"""
import json
import os
import re
import subprocess
import sys


def _same(have, expected):
    """Equal as text, or as numbers (so live '1' matches derived 1.0)."""
    if have is None:
        return False
    if str(have) == str(expected):
        return True
    try:
        return float(have) == float(expected)
    except ValueError:
        return False


def main():
    derived_file = os.environ.get("DERIVED_FILE", "/etc/patroni/derived.json")
    patroni_conf = os.environ.get("PATRONI_CONF", "/etc/patroni/patroni.yml")
    try:
        with open(derived_file) as handle:
            want = json.load(handle)["pg_auto"]
    except (OSError, ValueError, KeyError) as exc:
        print(f"DRIFT CHECK SKIPPED: cannot read {derived_file}: {exc}")
        return 2

    result = subprocess.run(
        ["patronictl", "-c", patroni_conf, "show-config"],
        capture_output=True, text=True, check=False,
    )
    if result.returncode != 0:
        print(f"DRIFT CHECK SKIPPED: patronictl show-config failed: {result.stderr.strip()}")
        return 2
    live = result.stdout

    pg = want["postgresql"]
    pat = want["patroni"]
    checks = [
        ("max_connections", pg["max_connections"]),
        ("max_worker_processes", pg["max_worker_processes"]),
        ("max_parallel_workers", pg["max_parallel_workers"]),
        ("autovacuum_max_workers", pg["autovacuum_max_workers"]),
        ("random_page_cost", pg["random_page_cost"]),
        ("effective_io_concurrency", pg["effective_io_concurrency"]),
        ("ttl", pat["ttl"]),
        ("loop_wait", pat["loop_wait"]),
        ("retry_timeout", pat["retry_timeout"]),
    ]
    drift = 0
    for key, expected in checks:
        match = re.search(r"^\s*%s:\s*(\S+)" % re.escape(key), live, re.MULTILINE)
        have = match.group(1).strip("'\"") if match else None
        if not _same(have, expected):
            print(f"DRIFT {key}: derived={expected} live={have if have is not None else 'unset'}")
            drift += 1
    if drift:
        print(f"{drift} drift item(s). Re-run playbooks/00_Autotune.yml and the affected playbook.")
        return 1
    print("no drift: live DCS matches the derived configuration")
    return 0


if __name__ == "__main__":
    sys.exit(main())
