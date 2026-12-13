# Architecture Overview

> **Scope:** High-level view of the components, data flow, and network topology for this 3-node Patroni + pgpool-II cluster.

---

## Component Diagram

![Overview: clients, pgpool-II, three Patroni + PostgreSQL nodes with etcd, the pgBackRest repository and Ansible](architecture-overview.png)

*Simplified overview.* In the cluster pgpool-II runs on all three database nodes (watchdog, one VIP), replication flows from the current Patroni leader to both standbys, and Patroni's `on_role_change` callback tells pgpool which node leads. The detailed diagram below shows these.

### Detailed diagram

![Architecture: applications, the pgpool-II watchdog cluster with the VIP, PostgreSQL with Patroni, etcd, and the pgBackRest node](architecture.svg)

The same picture as text (the Patroni-to-pgpool callback is drawn in the image only):

```
┌─────────────────────────────────────────────────────────────────────────────┐
│                           APPLICATION LAYER                                 │
│  Your application connects to: pgpool-II VIP (192.168.122.200:9999)        │
└─────────────────────────────────────────────────────────────────────────────┘
                                    │
                                    ▼
┌─────────────────────────────────────────────────────────────────────────────┐
│                         pgpool-II CLUSTER (Watchdog)                        │
│  ┌─────────────┐    ┌─────────────┐    ┌─────────────┐                      │
│  │  pgpool-II  │    │  pgpool-II  │    │  pgpool-II  │   ← VIP floats here  │
│  │   (db1)     │◄───│   (db2)     │◄───│   (db3)     │   ← quorum = 2/3     │
│  └──────┬──────┘    └──────┬──────┘    └──────┬──────┘                      │
│         │                  │                  │                             │
│         └──────────────────┼──────────────────┘                             │
│                            ▼                                                │
│              ┌─────────────────────────────────┐                            │
│              │   Health checks + lag checks    │                            │
│              │   (observe only, no failover)   │                            │
│              └─────────────────────────────────┘                            │
└─────────────────────────────────────────────────────────────────────────────┘
                                    │
              ┌─────────────────────┼─────────────────────┐
              ▼                     ▼                     ▼
┌─────────────────────┐ ┌─────────────────────┐ ┌─────────────────────┐
│    POSTGRESQL       │ │    POSTGRESQL       │ │    POSTGRESQL       │
│     PRIMARY         │ │     REPLICA         │ │     REPLICA         │
│    (db1:5432)       │ │    (db2:5432)       │ │    (db3:5432)       │
│  ┌───────────────┐  │ │  ┌───────────────┐  │ │  ┌───────────────┐  │
│  │   Patroni     │  │ │  │   Patroni     │  │ │  │   Patroni     │  │
│  │   (Leader)    │  │ │  │   (Follower)  │  │ │  │   (Follower)  │  │
│  └───────┬───────┘  │ │  └───────┬───────┘  │ │  └───────┬───────┘  │
└──────────│──────────┘ └──────────│──────────┘ └──────────│──────────┘
           │                       │                       │
           └───────────────────────┼───────────────────────┘
                                   ▼
┌─────────────────────────────────────────────────────────────────────────────┐
│                           etcd CLUSTER (3 nodes)                            │
│  ┌─────────┐  ┌─────────┐  ┌─────────┐                                      │
│  │  etcd   │  │  etcd   │  │  etcd   │   ← Raft consensus: leader lock      │
│  │ (db1)   │  │ (db2)   │  │ (db3)   │   ← cluster state, config, TTL       │
│  └────┬────┘  └────┬────┘  └────┬────┘   ← quorum = 2/3                     │
│       │            │            │                                           │
│       └────────────┴────────────┘                                           │
└─────────────────────────────────────────────────────────────────────────────┘
```

Plus a **backup/monitoring node** (db-backup: 192.168.122.153):
- **pgBackRest** — receives archived WAL + makes full backups of the cluster; the repository is verified weekly (`pgbackrest verify`)
- **PMM Server** — monitoring web dashboard (optional Docker container, play 07)

---

## Two Watchdogs, Two Jobs

**Two watchdogs, two jobs.** *Patroni's watchdog* (`softdog` in the labs) is **fencing**: a primary that loses etcd quorum stops feeding it and the host resets, so a stale primary cannot keep writing. *pgpool-II's watchdog* only **manages the VIP** among the three pgpool nodes. Neither promotes a PostgreSQL node: only Patroni does. Patroni's `on_role_change` callback tells pgpool which node leads, and a 5-second timer corrects pgpool's backend state if that notification is missed; both only read Patroni.

The fencing design is in [Resilience](resilience.md) (softdog section); hardware watchdog behaviour was not validated, see [Limitations](../limitations.md).

## Component Roles

| Component | Role | Boundaries |
|-----------|------|------------|
| **PostgreSQL** (16 by default; 14 to 19 are supported, 16 and 18 were run in the lab) | Database engine — stores data, processes queries, streams WAL | Does not decide who is primary; does not fail over automatically |
| **Patroni** | Cluster manager — leader election, failover, replication orchestration, config management | Does not route client connections; does not pool connections |
| **etcd** | Distributed consensus store — holds leader lock, cluster state, configuration | Does not manage PostgreSQL; does not understand SQL |
| **pgpool-II** | Connection middleware — routing, pooling, read balancing, VIP management | Does not manage PostgreSQL replication; does not elect leaders; runs **no** failover, failback or follow-primary command |
| **pgBackRest** | Backup & restore engine — full/incremental backups, archiving, PITR | Does not manage HA; does not route traffic |
| **PMM** | Monitoring — dashboards, alerting, query analytics (pg_stat_monitor) — optional (play 07) | Does not manage HA; is not required for failover |

---

## Data Flow Summary

1. **Application connects to the pgpool-II VIP** (`192.168.122.200:9999`) — it never talks to individual nodes
2. pgpool-II **routes writes** to the current PostgreSQL primary (Patroni tells it who leads; streaming replication checks confirm it)
3. pgpool-II **load-balances reads** across replicas (optional, `load_balance_mode = on`)
4. **Patroni** on each PostgreSQL node watches etcd for leadership changes
5. **etcd** holds the leader lock — only one Patroni can hold it at a time
6. When the primary fails, Patroni on a replica **acquires the lock and promotes** PostgreSQL
7. Patroni's `on_role_change` callback **tells the local pgpool-II who leads** (over PCP, it never touches PostgreSQL); pgpool-II's own checks confirm it, `auto_failback` re-attaches returning standbys, and a 5 s timer re-attaches a Leader that Patroni restarted in place. Clients are routed to the new primary
8. The **VIP moves** to the pgpool-II node that is currently the watchdog leader (independent of the PostgreSQL primary)
9. **pgBackRest** keeps archiving WAL; **PMM** (optional) keeps graphing everything.

---

## Network Endpoints

| Service | Port | Source → Destination | Purpose |
|---------|------|----------------------|---------|
| SSH | 22 | Admin → All nodes | Remote administration |
| **pgpool-II (VIP)** | **9999** | App servers → VIP | **Client connection endpoint** |
| PCP (pgpool control) | 9898 | Admin → All nodes, and DB node ↔ DB node | pcp_* admin commands; the switchover signal script calls PCP on the other pgpool nodes. PCP has no access list, so firewall it to the DB-node subnet |
| Watchdog control (wd_port) | 9000 | All nodes ↔ All nodes | pgpool-II watchdog inter-node control |
| Watchdog heartbeat | 9694 | All nodes ↔ All nodes | pgpool-II watchdog heartbeat lifecheck (must differ from wd_port 9000) |
| PostgreSQL | 5432 | All nodes ↔ All nodes | Replication + pgpool health checks (TLS when `pg_ssl` is on) |
| Patroni REST API | 8008 | All nodes ↔ All nodes | Health checks, `patronictl` |
| etcd client | 2379 | All nodes ↔ All nodes | Patroni ↔ etcd communication |
| etcd peer | 2380 | All nodes ↔ All nodes | etcd Raft (cluster) communication |
| pgBackRest | 22 (SSH) | PG nodes → backup node | WAL archiving / backups |
| PMM Server | 443 | Admin / PG nodes → backup node | Monitoring web UI (HTTPS), optional |

> 🔥 **Firewall rule:** Allow these ports **only between cluster nodes** (source = cluster subnet). Do not expose etcd, the Patroni REST API, or PostgreSQL directly to application networks — **only the pgpool-II VIP**.

---

## Configuration and Verification Planes

Besides the three runtime planes, two planes exist around the cluster. They hold no traffic and no state of their own.

```
 CONFIGURATION PLANE (before and during deployment)

   measure every node ──► pg_autotune (one pure function) ──► .autotune/derived.json
   cores, RAM, cgroup      formulas in filter_plugins/         (control node, gitignored)
   storage, WAL, fsync     pg_autotune.py; refuses unsafe             │
   RTT, clock, NTP         input instead of guessing                  ▼
   [playbook 00]                                     playbooks 02 etcd · 03 Patroni/PostgreSQL/kernel
                                                     04 pgpool · 05 pgBackRest   (all read pg_auto.*)

 VERIFICATION PLANE (after deployment, read-only)

   daily   pg-config-drift.timer          live Patroni DCS  vs  derived.json         [playbook 06]
   weekly  pgbackrest-restore-test.timer  repository verify (backup node) and a
                                          scratch restore + SELECT 1 (DB nodes)     [playbook 05]
   on demand  playbook 08                 drift, pool-size input, non-SCRAM roles,
                                          etcd certificate expiry
```

- **One source of values.** The Ansible path measures with playbook 00; the by-hand path runs `tools/pg_autotune.py` on facts you read yourself (manual Step 0). Both use the same formulas, so a value cannot differ between etcd, Patroni, pgpool and the kernel.
- **Changes go one way.** On a new cluster you change a value by re-running 00 and the affected playbook; on a running one you use `patronictl edit-config` (playbook 03 refuses to re-run over an existing install). Nothing in the verification plane edits the DCS or restarts a service; a failed check only fails a systemd unit, which `systemctl --failed` and the journal show.
- **Patroni owns the settings that need a restart.** The derived PostgreSQL parameters go into the Patroni DCS. Applying a changed value to a running cluster is a human step, replicas first.

## Authentication

Every database login uses SCRAM-SHA-256: client to PostgreSQL, client to pgpool, pgpool to PostgreSQL, and replication. The one MD5 use is the pgpool PCP admin hash, because pgpool 4.7 accepts only that format in `pcp.conf`. See [Authentication](authentication.md).

---

## Why This Separation Matters

Patroni owns the data plane (which node is primary, replication, failover) and pgpool-II owns the access plane (where clients connect, pooling, routing, the VIP). They never compete for leadership; see [pgpool-II](pgpool.md#why-patroni-manages-postgresql-ha-and-pgpool-ii-sits-in-front).

---

## Further Reading

- [Resilience & Self-Healing](resilience.md) — architectural hardening