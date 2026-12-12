# Tests

Everything in this directory runs WITHOUT a live cluster unless stated
otherwise. The offline tests run in CI on every push.

## Offline unit tests (CI-blocking, no cluster needed)

```bash
python3 -m unittest discover -s tests -v
```

| File | What it proves |
|------|----------------|
| `test_pg_autotune.py` | Worked examples, refusals, PostgreSQL 14-19 handling, overrides |
| `test_pg_autotune_fuzz.py` | 4000 random clusters: every result either is refused or satisfies the safety invariants (pgpool vs max_connections, worst-case memory, Patroni and etcd timing) |
| `test_render_templates.py` | Renders the inline `patroni.yml`, `pgpool.conf` and `pgbackrest.conf` templates with Ansible's own engine and compares the parsed result with the derived values. Also checks that `pg_hba` and `pool_hba.conf` contain no `md5`, `trust` or `0.0.0.0/0`, and runs the password-encryption script against a fake `pg_enc`. Needs `ansible-core` and `pyyaml`; skipped otherwise |

The render test caught a real defect: the pg_hba list in `patroni.yml` rendered as literal `\1` text on ansible-core 2.22. These tests do **not** replace a lab run: they cannot show how PostgreSQL, Patroni or pgpool behave.

## Lab scripts (you run them on the 3-VM lab)

Start with [lab/RUNBOOK.md](lab/RUNBOOK.md): the phase-by-phase procedure, pass criteria, what to save and how to reset.

| Script | Purpose |
|--------|---------|
| `lab/preflight.sh` | Control-node checks before the first playbook: ansible-core, collection, placeholder passwords, inventory, SSH, NTP |
| `lab/p8_verify.sh` | Compares derived values with live `SHOW` output, pending restarts and drift on each DB node |
| `lab/measure_estimates.sh` | Measures resident memory per backend to calibrate the 10 MB estimate |

## Sizing self-test (CI-blocking, no cluster needed)

```bash
ansible-playbook tests/sizing_selftest.yml
```

Feeds three fake hardware profiles (4c/8GB, 16c/64GB, 64c/512GB) through the
calculator in `filter_plugins/pg_autotune.py`, asserts every derived value,
and checks that mixed hardware and an invariant-breaking override are refused. Runs entirely on
local "hosts" with static facts - part of the CI workflow.

## Failover measurement tooling (needs a live cluster)

Run these from a separate host during every failover test:

| Script | Purpose |
|--------|---------|
| `scripts/canary_writer.sh` | Inserts a canary row continuously; logs every acknowledged commit with a timestamp |
| `scripts/canary_analyze.sh` | Compares the canary log against the table: lost acknowledged commits (RPO evidence) and the max client-visible write gap (RTO evidence) |
| `scripts/splitbrain_probe.sh` | Connects directly to every DB node once per second; flags any moment with more than one writable node |

One-time setup for the canary (against the write endpoint):

```sql
CREATE ROLE canary LOGIN PASSWORD '...';
CREATE DATABASE canary OWNER canary;
CREATE TABLE canary (id bigint PRIMARY KEY, ts timestamptz DEFAULT now());
```

`scripts/app_simulator.py` is a purchase-application workload you can point at the VIP for the load step of the runbook.
