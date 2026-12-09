# R1 Access-Layer Validation Runbook

Execution guide for the **roadmap R1 gates** — validating the HAProxy + PgBouncer
default track side-by-side with the running pgpool, before any application
cutover. Each step records evidence; the campaign is the gate the roadmap
defines, not a suggestion (see [architecture-roadmap.md](../architecture-roadmap.md) §7).

## 0. Prerequisites

- Cluster deployed (playbooks 01–06, 08) and healthy: `patronictl -c /etc/patroni/patroni.yml list`
  shows 1 Leader + 2 running replicas.
- `variables.yaml` populated; the new layer uses `haproxy_vip_address`
  (default `192.168.122.201`) — **distinct** from pgpool's `vip_address`.
- Operator host has: `tests/scripts/` from this repo, SSH to all DB nodes as root,
  `psql`, `jq`, `socat`.

## 1. Deploy the access layer (side-by-side)

```bash
ansible-playbook -i hosts playbooks/10_Deploy_HAProxy_PgBouncer.yml
```

Expected: PgBouncer fleet instances `pgbouncer@txn-N` / `pgbouncer@sess-N` active,
`haproxy` active, `keepalived` active, and the final verification tasks green
(fleet serving; `max_packet_size` verified via the admin console).

## 2. Smoke checks

```bash
# Write endpoint (:5000) — must reach the primary
psql "host=192.168.122.201 port=5000 user=postgres dbname=postgres" -c 'SELECT pg_is_in_recovery();'   # f

# Read endpoint (:5001) — must answer (any of the 3 nodes)
psql "host=192.168.122.201 port=5001 user=postgres dbname=postgres" -c 'SELECT pg_is_in_recovery();'

# Session endpoint (:5002) — session state must work
psql "host=192.168.122.201 port=5002 user=postgres dbname=postgres" -c 'SET application_name = x; SELECT current_setting($$application_name$$);'

# VIP ownership
ip -4 addr show | grep 192.168.122.201     # exactly ONE node holds it
```

## 3. Prepare the instruments

```bash
mkdir -p tests/results/r1
# Canary against the write endpoint (background)
PGHOST=192.168.122.201 PGPORT=5000 PGUSER=canary PGDATABASE=canary \
  tests/scripts/canary_writer.sh tests/results/r1 0.2 &
# Split-brain probe against the DB nodes directly (background)
PGUSER=postgres PGDATABASE=postgres SPLITBRAIN_LOGDIR=tests/results/r1 \
  tests/scripts/splitbrain_probe.sh 192.168.122.160 192.168.122.161 192.168.122.162 &
```

Canary table setup (once, against :5000):

```sql
CREATE ROLE canary LOGIN PASSWORD '...';
CREATE DATABASE canary OWNER canary;
CREATE TABLE canary (id bigint PRIMARY KEY, ts timestamptz DEFAULT now());
```

## 4. Run the gates

### 4.1 Durability + RTO gate — the 50-run campaign

```bash
PG_NODES="192.168.122.160 192.168.122.161 192.168.122.162" \
  tests/scripts/r1_gate_campaign.sh 50 tests/results/r1 <RTO_BUDGET_SEC>
```

Pass: `50/50 failovers, 0 lost acknowledged commits, 0 split-brain samples`.
The RTO budget comes from the Phase 0 requirements sheet — **not** from the
old pgpool baseline.

### 4.2 Read-distribution gate (reads served by all 3 nodes)

While read traffic flows (pgbench or the app simulator against :5001):

```bash
PGHOST=192.168.122.201 PGPORT=5001 PGUSER=... pgbench -S -c 16 -j 4 -T 60 canary &
SSH_USER=root tests/scripts/read_distribution.sh 5 6 192.168.122.160 192.168.122.161 192.168.122.162
```

Pass: every backend `dbN` shows non-zero `pg_readonly` bytes.

### 4.3 Pooler-kill chaos test (roadmap §3.2 availability cost)

```bash
SSH_USER=root tests/scripts/pooler_kill_test.sh 192.168.122.160 txn-1 tests/results/r1 5
```

Records the client-visible gap when one fleet instance dies. Pass within the
agreed budget; the number goes in the evidence table either way.

### 4.4 Quorum-commit A/B (roadmap §4)

```bash
# Baseline: FIRST-1 (default patroni_synchronous_mode: true) — record commit p50/p99
# Then set patroni_synchronous_mode: "quorum" in variables.yaml and apply via
#   ansible-playbook -i hosts playbooks/03_Configure_Patroni.yml  (config only; guarded cleanup skipped)
#   or patronictl edit-config -s synchronous_mode=quorum --force
# Re-run 4.1's campaign and compare commit latency + durability behaviour
# under a single-standby failure.
```

Record: commit p50/p99 in each mode, and the write-block behaviour when the
sync standby is killed (FIRST-1 may fall to async; quorum should keep
acknowledging via the second standby).

### 4.5 Pooler-instance kill under load, etcd-outage VIP behaviour

Record what the VIP does when etcd quorum is lost (chaos scenario 5) and when
the access layer on the VIP node dies. These are the roadmap §5.3 decision
inputs — the observed behaviour goes in the evidence table, not an assumption.

### 4.6 Container integration test (deploy-level check, runs in CI)

`tests/integration/` runs the access layer end to end in containers before any
host is touched:

```bash
ansible-playbook -i tests/integration/hosts.yml tests/integration/render-configs.yml
./tests/integration/run.sh up      # asserts, or: ./run.sh assert / ./run.sh down
```

`render-configs.yml` extracts the *actual* config templates and auth SQL from
`playbooks/10_Deploy_HAProxy_PgBouncer.yml`, and reads the fleet definitions and
hardening knobs from the playbook and `variables.yaml.example`. Only sandbox
concerns are substituted, each one by name in the file header.

What it proves (each assertion passes only against a live stack):

- Writes land on PostgreSQL through `:5000`, reads through `:5001`, session
  access through `:5002`, and the backend is PostgreSQL 16.
- The transaction pool really runs `pool_mode=transaction`; the session pool
  really runs `pool_mode=session` (from `SHOW CONFIG`, not from the template).
- The port contract holds: 6432 transaction, 6433 session.
- `auth_query` + `userlist.txt` + `auth_dbname` wiring works, and a wrong
  password or unknown role is rejected rather than silently accepted.
- `max_packet_size` is applied and stays at or below the 256 MB ceiling.
- `peer_id` parses, so the `[peers]` block is valid for a peered fleet.

What it deliberately cannot prove — keep these on the lab gates:

- HAProxy health checks against Patroni (`httpchk` lines are removed: no REST
  API in the sandbox), so failover timing stays a §4.1 gate.
- Cancel-request forwarding between real peers (one container per fleet).
- keepalived/VIP behaviour, systemd `MemoryMax`, non-root and `NoNewPrivileges`
  (container runs its own user), and all sizing arithmetic.

The test is mutation-checked: changing the transaction fleet to
`pool_mode: session` in playbook 10 fails it.

### 4.7 R3 — pgpool-free state, on the lab

After decommissioning pgpool in the repo, `playbooks/06_Configure_Cluster_Health.yml`
was deployed to the running lab (db1 `.160` / db2 `.161` / db3 `.162`) to check the
rewritten monitor against real hosts:

```bash
ansible-playbook -i hosts playbooks/06_Configure_Cluster_Health.yml
```

Result on every node — `RESULT OK`, exit 0:

```
db1 (VIP holder): leader=debian-db3 leader_writable=1 etcd=3/3 access_ports=5/5 access_svc_down=none vip=1
db3 (leader):     leader=debian-db3 leader_writable=1 etcd=3/3 access_ports=5/5 access_svc_down=none vip=0
```

`vip=1` only on the node holding the VIP is correct: keepalived moves it
independently of database leadership, so the monitor reports presence, not
ownership. Prometheus textfile output carries `access_layer_ports_listening 5`,
`access_layer_ports_expected 5`, `access_layer_services_down 0` — and **zero**
`pgpool_*` metrics.

Negative path, run on db3 without touching the stack: a bogus unit name and an
unused port produced `CRITICAL access-layer units down: nonexistent-svc` and
`CRITICAL access-layer ports listening 1/2`, exit 1. The check detects.

Re-running the playbook reports `changed=0` on all three nodes, and the leftover
`/etc/logrotate.d/patroni-pgpool` from the pre-R3 deploy is removed by the
playbook (it kept rotating a `/var/log/pgpool` directory that no longer exists —
found by deploying and looking, not by reading the diff).

Not covered here: a **from-scratch** `site.yml` build on clean VMs. The lab was
converted in place, so the new play order (08 → 10 → 06) has been verified by
syntax check and by 06 running against the live access layer, not by a fresh
provision.

## 5. Evidence table (fill in during the run)

| Gate | Target (from Phase 0 sheet) | Measured | Pass? |
|---|---|---|---|
| Hard-crash failovers, zero lost commits | 50/50 | | |
| Client-visible RTO | ≤ budget | | |
| Split-brain samples | 0 | | |
| Reads on all 3 nodes | all non-zero | | |
| Pooler-kill client gap | ≤ budget | | |
| Commit p50/p99 — FIRST-1 / quorum | | | |
| etcd fsync p99 under load | < 10 ms | | |
| 24 h soak at 1.5× peak | stable | | |

## 6. Outcomes

- **All green** → proceed to roadmap R2 (shadow traffic, app-by-app cutover;
  rollback = repoint to pgpool's VIP).
- **Durability/RTO gate fails** → stop; the failure mode goes into the
  architecture decision record before anything is retried.
- **Read-distribution gate fails** → check HAProxy health-check reachability
  (`/read-only` per node) before touching the pooler config.

The campaign artifacts (`acked.log`, `splitbrain.log`, `*.report.txt`) are the
evidence — commit them under `tests/results/<date>-r1/` like the 2026-08-12
campaign.
