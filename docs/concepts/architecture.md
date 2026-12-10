# Architecture Overview

> **Scope:** High-level view of the components, data flow, and network topology
> for this 3-node Patroni + HAProxy + PgBouncer cluster. (pgpool-II was removed
> in roadmap R3; see [Architecture Roadmap](../architecture-roadmap.md).)

---

## Component Diagram

```
┌─────────────────────────────────────────────────────────────────────────────┐
│                           APPLICATION LAYER                                 │
│  Connect to: HAProxy VIP 192.168.122.201                                   │
│    :5000 writes   :5001 reads (all 3 nodes)   :5002 session-pinned traffic │
└─────────────────────────────────────────────────────────────────────────────┘
                                    │
                                    ▼
┌─────────────────────────────────────────────────────────────────────────────┐
│  ACCESS LAYER (same three services on every node)                          │
│                                                                             │
│  keepalived ── floats the VIP, tracked against HAProxy health (VRRP)       │
│  HAProxy ───── :5000 / :5001 / :5002                                       │
│                 health check: GET /primary (or /read-only) on :8008        │
│                 inter 1s fall 2 rise 2, on-marked-down shutdown-sessions    │
│  PgBouncer ─── peered so_reuseport fleet                                   │
│                 pgbouncer@txn-1  :6432  transaction pooling                 │
│                 pgbouncer@sess-1 :6433  session pooling                     │
│                 auth_query → PostgreSQL (no plaintext pool_passwd)          │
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
- **pgBackRest** — receives archived WAL + makes full backups of the cluster
- **PMM Server** — monitoring web dashboard (Docker container; **optional, disabled by policy** — play 07 is commented out in `site.yml`)

---

## Component Roles

| Component | Role | What It Does NOT Do |
|-----------|------|---------------------|
| **PostgreSQL 16** | Database engine — stores data, processes queries, streams WAL | Does not decide who is primary; does not fail over automatically |
| **Patroni** | Cluster manager — leader election, failover, replication orchestration, config management | Does not route client connections; does not pool connections |
| **etcd** | Distributed consensus store — holds leader lock, cluster state, configuration | Does not manage PostgreSQL; does not understand SQL |
| **HAProxy** | TCP load balancer — the port contract (`:5000`/`:5001`/`:5002`), health checks, connection cut-off on role change | Does not pool connections; does not decide who is primary |
| **PgBouncer** | Connection pooler — transaction pool (`:6432`) and session pool (`:6433`), multiplexing clients onto a bounded server pool | Does not route to a specific node; does not know about replication |
| **keepalived** | VIP manager — floats `192.168.122.201` via VRRP, tracked against **HAProxy** health | Does not follow database leadership — by design |
| **pgBackRest** | Backup & restore engine — full/incremental backups, archiving, PITR | Does not manage HA; does not route traffic |
| **PMM** | Monitoring — dashboards, alerting, query analytics (pg_stat_monitor) — **optional, disabled by policy** | Does not manage HA; is not required for failover |

---

## Data Flow Summary

1. **Application connects to the HAProxy VIP** (`192.168.122.201`) on the port
   that matches what it is doing — `:5000` writes, `:5001` reads, `:5002`
   session-pinned work. It never talks to individual nodes.
2. **HAProxy** opens a connection to a PgBouncer instance (`:6432` or `:6433`).
3. **PgBouncer** multiplexes many clients onto a bounded pool of server
   connections, authenticating via `auth_query` against PostgreSQL.
4. **Patroni** on each PostgreSQL node watches etcd for leadership changes.
5. **etcd** holds the leader lock — only one Patroni can hold it at a time.
6. When the primary fails, Patroni on a replica **acquires the lock and promotes**
   PostgreSQL (quorum commit, so the remaining voters acknowledge).
7. **HAProxy notices via its health checks** — `GET /primary` against the
   Patroni REST API on `:8008`, `inter 1s fall 2` — and stops sending writes
   to the old primary. `on-marked-down shutdown-sessions` closes established
   connections so clients fail fast instead of hanging.
8. **keepalived moves the VIP only if HAProxy on that node is unhealthy.** The
   VIP deliberately does **not** follow database leadership: a DB failover does
   not move client traffic, and a hung HAProxy *is* detected.
9. **pgBackRest** keeps archiving WAL; **PMM** keeps graphing everything (where enabled).

---

## Network Endpoints

| Service | Port | Source → Destination | Purpose |
|---------|------|----------------------|---------|
| SSH | 22 | Admin → All nodes | Remote administration |
| **HAProxy writes (VIP)** | **5000** | App servers → VIP | **Write path** (`GET /primary` health check) |
| **HAProxy reads (VIP)** | **5001** | App servers → VIP | **Read path**, `balance roundrobin` across all 3 nodes (`GET /read-only`) |
| **HAProxy session (VIP)** | **5002** | App servers → VIP | Session-pool path (`SET`, advisory locks) |
| PgBouncer transaction | 6432 | HAProxy → local node | Transaction pooling |
| PgBouncer session | 6433 | HAProxy → local node | Session pooling |
| PostgreSQL | 5432 | Access layer → DB, node ↔ node | Queries + replication |
| Patroni REST API | 8008 | HAProxy → all nodes; admin → all nodes | Health checks (`/primary`, `/read-only`), `patronictl` |
| etcd client | 2379 | All nodes ↔ All nodes | Patroni ↔ etcd communication |
| etcd peer | 2380 | All nodes ↔ All nodes | etcd Raft (cluster) communication |
| VRRP | 112 (IP proto) | All nodes ↔ All nodes | keepalived VIP election |
| pgBackRest | 22 (SSH) | PG nodes → backup node | WAL archiving / backups |
| PMM Server | 443 | Admin / PG nodes → backup node | Monitoring web UI (HTTPS) — **optional, disabled by policy** |

> 🔥 **Firewall rule:** Allow the internal ports (5432, 8008, 2379, 2380, 112)
> **only between cluster nodes** (source = cluster subnet). Do not expose
> etcd, the Patroni REST API, or PostgreSQL directly to application networks —
> only the **HAProxy VIP ports (5000/5001/5002)**. PgBouncer's 6432/6433 is
> reached by HAProxy on the same host and needs no external exposure.

---

## Why This Separation Matters

**Patroni owns the data plane** (which PostgreSQL node is primary, replication,
failover, slots, config).
**HAProxy + PgBouncer own the access plane** (where clients connect, connection
multiplexing, the port contract, and the VIP).

They do not fight over leadership. Patroni is the single source of truth for
PostgreSQL; HAProxy does not need to know — it only needs to know *whether each
backend will accept a write*, which it asks the Patroni REST API every second.
That is why a DB failover does not move the VIP, and why the two planes can be
changed independently.

The two planes fail differently, which is the point:

| Failure | Data plane (Patroni/etcd) | Access plane (HAProxy/PgBouncer/keepalived) |
|---|---|---|
| Primary dies | new leader elected, quorum commit continues | health checks pull the dead backend in ~2 s |
| One pooler instance dies | unaffected | that node's clients reconnect via the fleet |
| HAProxy on the VIP node dies | unaffected | keepalived moves the VIP to a healthy node |
| etcd quorum lost | writes stop (no leader) | VIP keeps serving — reads only until a leader returns |

---

## Further Reading

- [Architecture Roadmap](../architecture-roadmap.md) — the access-layer decision, migration plan and gates
- [Patroni + pgpool-II vs HAProxy + PgBouncer](../solutions/patroni-pgpool-vs-haproxy-pgbouncer.md) — why pgpool was rejected (ADR)
- [Patroni Promotion Mechanism](../solutions/patroni-promotion-mechanism.md) — how failover works internally
- [Preferred Primary Node](../solutions/preferred-primary-node.md) — configuring failover_priority
- [Resilience & Self-Healing](resilience.md) — architectural hardening
- [R1 Access-Layer Validation](../operations/r1-access-layer-validation.md) — the measured evidence for this design
