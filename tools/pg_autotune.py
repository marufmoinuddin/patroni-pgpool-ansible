#!/usr/bin/env python3
"""Run the pg_autotune calculator by hand (no Ansible needed).

Reads facts as JSON on stdin and prints the derived configuration as JSON.
It uses the same module as the Ansible filter, so the by-hand path and the
playbook path always produce the same numbers.

Input shape (see docs/deployment/manual.md, "Step 0"):

  {
    "nodes": [
      {"name": "db1", "cores": 8, "ram_mb": 32768,
       "cgroup_cpu_max": "max 100000", "cgroup_mem_max": "max",
       "storage": "nvme", "wal_gb": 200,
       "wal_free_gb": 150, "data_free_gb": 300,
       "ntp_synced": true, "rtt_max_ms": 0.4}
    ],
    "pool_pairs": 4                      (optional)
  }

Usage:
  python3 tools/pg_autotune.py < facts.json > derived.json
  python3 tools/pg_autotune.py --overrides '{"patroni.ttl": 25}' < facts.json
"""
import argparse
import importlib.util
import json
import pathlib
import sys

MODULE = pathlib.Path(__file__).resolve().parent.parent / "filter_plugins" / "pg_autotune.py"


def load_calculator():
    spec = importlib.util.spec_from_file_location("pg_autotune", MODULE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--overrides", default="{}", help="JSON object of dotted.key -> value")
    args = parser.parse_args()
    calc = load_calculator()
    facts = json.load(sys.stdin)
    try:
        result = calc.compute(facts, json.loads(args.overrides))
    except calc.AutotuneError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    json.dump(result, sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
