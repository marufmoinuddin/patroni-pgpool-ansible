# Tests

Everything in this directory runs WITHOUT a live cluster unless stated
otherwise. The recorded evidence from the 2026-08-12 lab campaign lives in
[results/](results/).

## Sizing self-test (CI-blocking, no cluster needed)

```bash
ansible-playbook -i tests/sizing_test_inventory/hosts.yml tests/sizing_selftest.yml
```

Feeds three fake hardware profiles (4c/8GB, 16c/64GB, 64c/512GB) through the
sizing formulas in `group_vars/all/sizing.yml`, asserts every computed value,
the guard rails, the rendered Patroni parameters, the sysctl render, and the
access-layer pool sizing (which now derives from the CPU budget, not pgpool's
worst case). Runs entirely on local "hosts" with static facts - part of the CI
workflow.

## Failover measurement tooling (needs a live cluster)

Run these from a separate host during every failover test:

| Script | Purpose |
|--------|---------|
| `scripts/canary_writer.sh` | Inserts a canary row continuously; logs every acknowledged commit with a timestamp |
| `scripts/canary_analyze.sh` | Compares the canary log against the table: lost acknowledged commits (RPO evidence) and the max client-visible write gap (RTO evidence) |
| `scripts/splitbrain_probe.sh` | Connects directly to every DB node once per second; flags any moment with more than one writable node |
| `scripts/read_distribution.sh` | **Roadmap R1 gate:** samples HAProxy's admin socket on every node and proves reads are served by all 3 backends on the `:5001` listener |
| `scripts/pooler_kill_test.sh` | **Roadmap §3.2 chaos test:** kills one PgBouncer fleet instance under canary load and measures the client-visible write gap against a budget. Fails closed: no measurable window ⇒ FAIL (a missing `bc` used to make it print PASS unconditionally) |
| `scripts/fsync_latency_probe.py` | **Roadmap §6 gate:** measures WAL `fdatasync` latency percentiles on the etcd data directory's filesystem; `--max-p99 10` makes it exit 1 over budget |
| `scripts/r1_gate_campaign.sh` | **Roadmap R1 gate:** drives N consecutive hard-crash failovers and fails on any lost acknowledged commit, split-brain sample, or RTO overrun. Runbook: [docs/operations/r1-access-layer-validation.md](../docs/operations/r1-access-layer-validation.md) |

One-time setup for the canary (against the write endpoint):

```sql
CREATE ROLE canary LOGIN PASSWORD '...';
CREATE DATABASE canary OWNER canary;
CREATE TABLE canary (id bigint PRIMARY KEY, ts timestamptz DEFAULT now());
```

## Repository invariants (no cluster needed)

| Test | Purpose |
|---|---|
| `r3_decommission_selftest.yml` | **Roadmap R3 regression guard:** fails if pgpool returns — a re-added `import_playbook`, a re-added package *install* (purging a converted host is still allowed), a resurrected PCP/watchdog call in the health monitor, or a re-added `sz_pgpool_*` / `pgpool_*` variable. Also pins the play order (access layer before the health monitor) and the access layer's hardening contract. Mutation-tested against all three re-introduction paths. |

## Workload and fault-injection harness (needs a live cluster)

| Script | Purpose |
|--------|---------|
| `scripts/failover_test_harness.sh` | Controlled failover driver (stop/kill/restart/VM actions, dry-run by default) |
| `scripts/txn_workload.sh` | Client-confirmed write workload for failover validation (writes via the HAProxy VIP, credentials from `PGPASSWORD`/`PGPASSFILE`) |
| `scripts/splitbrain_probe.sh` | Per-node writability observer for failover iterations (replaces the retired pgpool-era `step4_observer.sh`) |
| `scripts/read_distribution.sh` | Routing observer: proves the `:5001` reads listener reaches all 3 backends |
| `scripts/app_simulator.py` | Realistic customer-facing purchase application |
| `scripts/bulk_failover_test.py` | Repeated failover iterations with result capture |

## Recorded results

`results/<date>-<campaign>/` holds the evidence from lab campaigns
(deploy recaps, per-test reports, data-integrity checks). These files are
committed on purpose - they are the repository's validation record.
