# PostgreSQL High Availability: Patroni, etcd and pgpool-II

![License: MIT](https://img.shields.io/badge/license-MIT-blue) ![Tested: PostgreSQL 16 and 18](https://img.shields.io/badge/tested-PostgreSQL%2016%20%7C%2018-336791) ![Tested OS: CentOS Stream 9](https://img.shields.io/badge/tested%20OS-CentOS%20Stream%209-262577) ![Deploy: Ansible](https://img.shields.io/badge/deploy-Ansible-EE0000)

![Overview: clients, pgpool-II, three Patroni + PostgreSQL nodes with etcd, the pgBackRest repository and Ansible](docs/concepts/architecture-overview.png)

*Simplified overview:* pgpool-II runs on all three database nodes (watchdog, one VIP), and replication flows from the current Patroni leader to both standbys. The text diagram is under [Architecture at a Glance](#architecture-at-a-glance).

> An Ansible-driven PostgreSQL HA reference implementation, built around automated failover, quorum-synchronous replication, connection pooling, backup recovery and failure-injection testing. It can also be deployed by hand.

## Abstract

This repository deploys and evaluates a three-node PostgreSQL high-availability cluster using:

- **PostgreSQL** (Percona Distribution; implemented for 14–19, cluster-tested with 16 and 18) — synchronous streaming replication (`synchronous_mode: quorum` by default)
- **Patroni** — cluster management, leader election and automated failover
- **etcd** — the distributed consensus store that holds the leader lock
- **pgpool-II** (4.7) — connection pooling, read/write routing and the floating VIP (its watchdog moves the VIP only)
- **pgBackRest** — physical backups, WAL archiving and point-in-time recovery
- **Ansible** — deployment, configuration and verification (playbooks 00–09); the same steps are documented for a by-hand deployment
- **PMM** — optional dashboards and alerts (playbook 07)

Beyond deployment, the repository holds an automated read-only post-deployment verifier, a transaction-level canary that checks acknowledged writes, failure-injection harnesses, tested operator runbooks, and the measured evidence behind every number in the docs.

**Platforms.** Implemented for CentOS Stream 9 / RHEL 9 (Percona packages) and Debian 12 / Ubuntu (PGDG pgpool-II). Run on a cluster: CentOS Stream 9.

**Status.** A tested HA reference implementation, validated in KVM labs. It is not production-certified; read [Validation status](docs/evidence/validation-status.md) and [Limitations](docs/limitations.md) before relying on it.

> **Latest results (December 2026, CentOS Stream 9, PostgreSQL 16 and 18, `synchronous_mode: quorum`).** A planned switchover costs about 3.5 s of writes, a primary power-off 25–28 s, and a standby power-off 2.5 s. A 120 s partition of the primary cost 22 s of writes, and the canary recorded **0 lost acknowledged commits** there and in a 70-minute steady-load soak (no faults injected during the soak). These are measured lab results on one workstation, not universal guarantees. Details: [docs/evidence/](docs/evidence/) and [Choosing a Design](docs/concepts/choosing-a-design.md).

### Validation snapshot

| Area | Current evidence |
|------|------------------|
| Cluster | 3 PostgreSQL nodes, 3-member etcd, 3 pgpool-II nodes with one VIP, a backup node |
| OS / PostgreSQL | CentOS Stream 9; PostgreSQL 16 and 18 (TLS on for 18) |
| Replication | synchronous quorum (one standby confirms each commit) |
| Failover | planned switchover, `kill -9` of the primary's postgres, primary and VIP-holder power-off |
| Network | 120 s primary partition, 100 s watchdog split of the VIP holder |
| Durability check | acknowledged-write canary through the VIP, plus a split-brain probe |
| Backups | full-cluster point-in-time restore, scratch restore, weekly restore test |
| Longest soak | 70 minutes (steady load) |
| Deployment check | read-only post-deployment verifier; unit, render and fuzz tests in CI |

Source of truth: [Validation status](docs/evidence/validation-status.md) (dates, versions, scenarios per run). Everything not in that table is in [Limitations](docs/limitations.md).

---

## Documentation

The docs live in `docs/`, organized by topic and indexed in [docs/README.md](docs/README.md):

| Topic | Document |
|-------|----------|
| **Full index** | [Documentation Index](docs/README.md) |
| **Getting started** | [Quick Start (Ansible)](docs/getting-started/quick-start.md) · [Server Planning](docs/deployment/server-planning.md) |
| **Architecture & concepts** | [Architecture](docs/concepts/architecture.md) · [HA Concepts](docs/concepts/ha-fundamentals.md) · [Patroni Internals](docs/concepts/patroni-internals.md) · [pgpool-II](docs/concepts/pgpool.md) · [Authentication](docs/concepts/authentication.md) |
| **Deployment** | [Manual (by hand)](docs/deployment/manual.md) · [Repository Contents](docs/deployment/repository-contents.md) |
| **Operations** | [Daily Commands](docs/operations/operations.md) · [Runbooks](docs/operations/runbooks.md) · [Resilience](docs/concepts/resilience.md) · [Security](docs/operations/security.md) |
| **Troubleshooting** | [Common Issues](docs/troubleshooting/troubleshooting.md) · [Limitations](docs/limitations.md) |

---

## Quick Start

```bash
# 1. Clone
git clone <repository-url> patroni-pgpool-ansible
cd patroni-pgpool-ansible

# 2. Configure (one extra collection is needed: ansible.posix)
ansible-galaxy collection install -r collections/requirements.yml
cp hosts.ini.example hosts            # → edit IPs
cp variables.yaml.example variables.yaml  # → fill in passwords
ansible-vault encrypt variables.yaml  # → recommended

# 3. Deploy (takes ~10-15 minutes)
ansible-playbook -i hosts site.yml --ask-vault-pass

# 4. Verify
patronictl -c /etc/patroni/patroni.yml list
psql -h 192.168.122.200 -p 9999 -U postgres -d postgres -c "SELECT 1;"
```

That's it. The cluster is up: apps connect to the **VIP** (`192.168.122.200:9999`) and never touch individual nodes. If the primary dies, Patroni + etcd elect a new one automatically; pgpool-II routes traffic to it; the VIP floats to a surviving pgpool node.
See the full [Quick Start guide](docs/getting-started/quick-start.md) for prerequisites, inventory, variables, and the post-deployment checklist.

---

## Architecture at a Glance

```
App → pgpool-II VIP 192.168.122.200:9999 (watchdog cluster, 3 nodes)
        ↓
   PostgreSQL Primary/Replicas (3 nodes) ← Patroni (leader election via etcd)
        ← etcd (3 nodes, Raft consensus, leader lock)
   ↘ pgpool back to → PG nodes
        ↘ VIP floats via watchdog quorum

Backup node (.153): pgBackRest (optional PMM Server Docker container)
```

**Patroni owns the data plane** — which node is primary, replication, failover, slots, config.
**pgpool-II owns the access plane** — where clients connect, connection pooling, query routing, VIP.

**Two watchdogs, two jobs.** *Patroni's watchdog* (`softdog` in the labs) is **fencing**: a primary that loses etcd quorum stops feeding it and the host resets, so a stale primary cannot keep writing. *pgpool-II's watchdog* only **manages the VIP** among the three pgpool nodes. Neither promotes a PostgreSQL node: only Patroni does. Patroni's `on_role_change` callback tells pgpool which node leads, and a 5-second timer corrects pgpool's backend state if that notification is missed; both only read Patroni.

---

## Hardening and Tuning (implemented)

The playbooks go beyond a basic install and are aimed at high-volume, low-tolerance workloads. The following areas are implemented in this repository; each is variable-driven and documented in `variables.yaml.example`:

| Area | What changed | Where |
|------------|--------------|-------|
| **Dedicated, secured etcd** | Optional TLS (server/peer/client certs, client-cert auth) for etcd, etcdctl, Patroni and the health monitor; auto-compaction, backend quota, heartbeat/election tuning. Dedicated `[etcd_nodes]` group supported. | `playbooks/02_Configure_Etcd.yml`, `playbooks/03_Configure_Patroni.yml`, `playbooks/06_Configure_Cluster_Health.yml` |
| **Patroni tuning, sync replication, failsafe** | `ttl 20 / loop_wait 5 / retry_timeout 5`; `synchronous_mode: quorum` (any 1 standby acknowledges, losing a standby does not stall writes); `failsafe_mode`; `max_slot_wal_keep_size`; watchdog device restricted to `postgres` mode `0600`; optional REST API auth/TLS/allowlist. | `playbooks/03_Configure_Patroni.yml` |
| **PostgreSQL, pgpool and OS tuning** | `playbooks/00_Autotune.yml` measures CPU and RAM (cgroup-aware), storage class, WAL volume, fsync latency, node-to-node RTT, clock skew and NTP sync. `filter_plugins/pg_autotune.py` then derives every PostgreSQL, Patroni, etcd, pgpool-II and kernel value in one pass, before bootstrap. Overrides are optional. | `playbooks/00_Autotune.yml`, `filter_plugins/pg_autotune.py`, `playbooks/02`–`05`, `roles/pg_sizing/` |
| **Security hardening (config side)** | Hardened `pg_hba`: subnet-scoped `scram-sha-256` rules (`pg_hba_subnets`); optional `ssl=on` with `hostssl` rules. | `playbooks/03_Configure_Patroni.yml` |
| **Backup** | `repo1-retention-full=2` + diff retention; async archiving with a bounded push queue; optional AES-256-CBC encryption; optional offsite S3 `repo2`; `pgbackrest check` after stanza creation. | `playbooks/05_Configure_Pgbackrest.yml` |

**Sizing:** every tunable is derived before bootstrap from measured facts (algorithm below). Playbook 06 installs a daily report-only drift timer (live DCS vs derived values) and playbook 05 a weekly backup verification (repository verify on the backup node, scratch restore on the DB nodes). Playbook 08 is a read-only check: DCS drift, the pool sizing input, and etcd certificate expiry. To change a value, re-run `playbooks/00_Autotune.yml` and the affected playbook, then restart pending parameters one node at a time (`patronictl restart <scope> <member> --pending`, replicas first).

**Auto-tuning** (formulas in [filter_plugins/pg_autotune.py](filter_plugins/pg_autotune.py)): measured facts in, derived configuration out. The only typed inputs are `autotune_pool_pairs` and the optional `autotune_overrides`.

```
memory       reserve_os = max(1 GB, 10% RAM); shared_buffers = min(25% RAM, 64 GB)
             backend_budget = RAM - reserve_os - 512 MB - shared_buffers
connections  budget = clamp(0.5 x backend_budget / 10 MB, max(100, 3 x cores), max(200, 10 x cores))
             max_connections = budget + 30
pgpool       server_budget = 0.8 x budget
             num_init_children = clamp(server_budget / max_pool, 16, 1024)
             max_pool = pool_pairs (default 4; playbook 04 recounts the live databases before writing pgpool.conf)
postgres     core set identical for PostgreSQL 14..19; version-only extras (io_workers on 18+) are emitted separately
postgres     work_mem = clamp((RAM - shared_buffers) x 0.2 / (9 x cores), 4, 256) MB
Patroni      RTT p99 <= 20 ms: ttl 20 / loop_wait 5 / retry 5; <= 100 ms: ttl 30 / loop_wait 5 / retry 10
etcd         heartbeat = clamp(max(RTT, 2 x fsync), 100, 500) ms; election = 10 x heartbeat
kernel       hugepages from shared_buffers; dirty writeback from each host's RAM
guards       refuse on: RAM < 3584 MB, mixed hardware (>10%), RTT > 100 ms, NTP not synced,
             pgpool demand > max_connections - 30, worst-case memory > 80% RAM
```

The per-backend memory (10 MB), the 512 MB stack reserve and the connection floor and ceiling are estimates. The first lab run measured 12 - 14 MB average resident memory per backend under 16 pgbench clients, with 1.5 - 1.7 GB still available per 4 GB node and no swap. Compute the same values by hand with `python3 tools/pg_autotune.py < facts.json` (manual, Step 0).

---

## License

MIT — Adapted from Percona reference architectures and the community HA patterns for PostgreSQL.