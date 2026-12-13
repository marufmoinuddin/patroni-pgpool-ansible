# Patroni + PostgreSQL + pgpool-II High Availability Cluster

> **Automated, validated, 3-node HA PostgreSQL 16** (with pgBackRest; PMM optional and disabled by policy) on CentOS Stream 9 / RHEL 9 and Debian 12 / Ubuntu — deployed with Ansible or by hand.

## Abstract

This repository deploys a **production-grade, 3-node high-availability PostgreSQL 16 cluster** on CentOS Stream 9 (RHEL-family) and Debian 12 Bookworm (Debian-family) VMs using:

- **Percona Distribution for PostgreSQL 16** — the database engine
- **Patroni** — the "brain" that watches the cluster and fails over automatically
- **etcd** — the distributed consensus store that holds the leader lock
- **pgpool-II + Watchdog** — the "traffic controller" that gives applications one Virtual IP (VIP)
  - **CentOS/RHEL:** pgpool-II 4.7 (Percona package, config in `/etc/pgpool-II`, watchdog inline in `pgpool.conf`)
  - **Debian/Ubuntu:** pgpool-II 4.7 (PGDG repo, config in `/etc/pgpool2`, watchdog params inline in `pgpool.conf`)
- **pgBackRest** — backup & point-in-time recovery
- **PMM** (Percona Monitoring & Management) — dashboards and alerts (**optional, disabled by policy** — playbook 07 is commented out in `site.yml`; see below)

You can deploy everything **automatically with Ansible** (recommended), or **step-by-step by hand** (great for learning exactly what is happening under the hood). Both paths are documented.

> **This architecture has been stress-tested with real fault injection.** 5 consecutive power-loss failovers, an asymmetric network partition test that uncovered and fixed a Patroni `archive-get` hang, a cascading failure test that identified etcd as a write-availability SPOF, and a switchover detection gap (~4 min) that was **fixed and measured** (active `on_role_change` callback + `sr_check_period = 3` → **~3–4 s write-availability gap**, 999/999 confirmed writes survived, 0 lost, no split-brain). These results come from a lab campaign on KVM virtual machines; its raw evidence is not included in this repository. The December 2026 real-cluster runs (CentOS Stream 9, PostgreSQL 16 and 18, TLS, partitions, a 70-minute soak, and a comparison with the Pgpool-with-manual-failover design) are summarised in [docs/evidence/](docs/evidence/) and [Choosing a Design](docs/concepts/choosing-a-design.md).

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
| **Troubleshooting** | [Common Issues](docs/troubleshooting/troubleshooting.md) |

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

Backup node (.153): pgBackRest (PMM Server Docker container is optional and disabled by policy)
```

![Architecture diagram](docs/concepts/architecture.svg)

**Patroni owns the data plane** — which node is primary, replication, failover, slots, config.
**pgpool-II owns the access plane** — where clients connect, connection pooling, query routing, VIP.

---

## Hardening and Tuning (implemented)

The playbooks go beyond a basic install and are aimed at high-volume, low-tolerance workloads. The following areas are implemented in this repository; each is variable-driven and documented in `variables.yaml.example`:

| Area | What changed | Where |
|------------|--------------|-------|
| **Dedicated, secured etcd** | Optional TLS (server/peer/client certs, client-cert auth) for etcd, etcdctl, Patroni and the health monitor; auto-compaction, backend quota, heartbeat/election tuning. Dedicated `[etcd_nodes]` group was already supported. | `playbooks/02_Configure_Etcd.yml`, `playbooks/03_Configure_Patroni.yml`, `playbooks/06_Configure_Cluster_Health.yml` |
| **Patroni tuning, sync replication, failsafe** | `ttl 20 / loop_wait 5 / retry_timeout 5`; `synchronous_mode: quorum` (any 1 standby acknowledges, losing a standby does not stall writes); `failsafe_mode`; `max_slot_wal_keep_size`; watchdog device restricted to `postgres` mode `0600` (was world-writable `0666`); optional REST API auth/TLS/allowlist. | `playbooks/03_Configure_Patroni.yml` |
| **PostgreSQL, pgpool and OS tuning** | `playbooks/00_Autotune.yml` measures CPU and RAM (cgroup-aware), storage class, WAL volume, fsync latency, node-to-node RTT, clock skew and NTP sync. `filter_plugins/pg_autotune.py` then derives every PostgreSQL, Patroni, etcd, pgpool-II and kernel value in one pass, before bootstrap. Overrides are optional. | `playbooks/00_Autotune.yml`, `filter_plugins/pg_autotune.py`, `playbooks/02`–`05`, `roles/pg_sizing/` |
| **Security hardening (config side)** | Hardened `pg_hba`: the `trust` replication rule and `0.0.0.0/0` catch-alls are gone, replaced by subnet-scoped `scram-sha-256` rules (`pg_hba_subnets`); optional `ssl=on` with `hostssl` rules. | `playbooks/03_Configure_Patroni.yml` |
| **Backup** | `repo1-retention-full=2` (was 1) + diff retention; async archiving with a bounded push queue; optional AES-256-CBC encryption; optional offsite S3 `repo2`; `pgbackrest check` after stanza creation. | `playbooks/05_Configure_Pgbackrest.yml` |

**Deliberately not implemented (yet):** replacing pgpool-II with HAProxy + PgBouncer as the access layer. A requirements sheet, baseline, chaos campaign and pilot are lab work you run yourself before production.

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

The per-backend memory (10 MB), the 512 MB stack reserve and the connection floor and ceiling are estimates. The first lab run measured 12 - 14 MB average resident memory per backend under 16 pgbench clients (RSS includes shared pages), with 1.5 - 1.7 GB still available per 4 GB node and no swap, so the estimate was kept. Compute the same values by hand with `python3 tools/pg_autotune.py < facts.json` (manual, Step 0).

---

## Known Limitations

Still open: the access-layer capacity redesign (decide on measured baseline numbers whether pgpool-II stays), the ansible-lint backlog (~300 findings, visible in the advisory CI job), and runtime validation of the non-root pgpool and TLS paths on a staging cluster.

---

## License

MIT — Adapted from Percona reference architectures and the community HA patterns for PostgreSQL.