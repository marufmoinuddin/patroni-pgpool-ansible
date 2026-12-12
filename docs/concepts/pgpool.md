# pgpool-II — The Traffic Controller

> **Scope:** What pgpool-II does in this architecture, what it deliberately does NOT do, the watchdog/VIP mechanism, and how applications connect.

---

## What pgpool-II Does

pgpool-II sits between applications and PostgreSQL. It provides:

| Feature | Description |
|---------|-------------|
| **Connection Pooling** | Reuses PostgreSQL connections — reduces overhead of frequent connect/disconnect |
| **Read/Write Splitting** | Sends SELECT to replicas, INSERT/UPDATE/DELETE to the primary (via `load_balance_mode`) |
| **Primary Detection** | Uses streaming replication checks (`sr_check`) to determine which backend is primary |
| **Virtual IP (VIP) Management** | The **watchdog** module manages a floating IP — applications connect to the VIP, not to individual nodes |
| **Backend health** | Health checks (`health_check_period`) detect a dead backend so pgpool stops sending queries to it |
| **PCP (Pgpool Control Protocol)** | Administrative interface for `pcp_*` commands (attach/detach nodes, promote, etc.) |

## What pgpool-II Does NOT Do

| Not pgpool-II's Job | Handled By |
|---------------------|------------|
| PostgreSQL replication management | Patroni |
| Leader election for PostgreSQL | Patroni + etcd |
| pg_basebackup / pg_rewind | Patroni |
| PostgreSQL configuration management | Patroni (via etcd) |
| Data consistency / split-brain prevention for PostgreSQL | Patroni + etcd |
| Promoting, demoting or re-cloning any node | Patroni (pgpool runs no command on failover) |

## Who Decides What

pgpool is only the connection pooler here. There is one writer of PostgreSQL state (Patroni), so the two cannot fight.

| Event | Patroni does | pgpool does |
|-------|--------------|-------------|
| Primary crashes | Elects and promotes a new primary | Detaches the dead backend and searches for the new primary for `search_primary_node_timeout` (10 s; the Patroni callback tells it who won if the election takes longer, and a long search would block re-attaching a primary Patroni restarted in place) |
| Clean switchover | Demotes and promotes | Its routing role is corrected by the Patroni `on_role_change` callback (talks only to pgpool via PCP); `sr_check` catches up if the callback is missed |
| Standby returns | Rebuilds and streams it | `auto_failback = on` re-attaches it once it streams from the primary |

In `pgpool.conf`, `failover_command`, `failback_command` and `follow_primary_command` are empty, `detach_false_primary` is off and there are no online-recovery settings. The Patroni callback and the 5 s sync timer (it re-attaches the Patroni Leader if pgpool detached it after an in-place restart, and repeats the role correction) only tell the local pgpool which node leads; neither changes PostgreSQL. A test (`tests/test_render_templates.py`) fails if a pgpool script gains a command that changes PostgreSQL.

## Why Patroni Manages PostgreSQL HA, and pgpool-II Sits in Front

**Separation of concerns:**

```
Patroni's Domain (Data Plane):
├── Which PostgreSQL node is primary?
├── Streaming replication setup
├── Failover / switchover execution
├── Replication slot management
├── Configuration distribution
└── Timeline history

pgpool-II's Domain (Access Plane):
├── Where do applications connect? (VIP)
├── Connection pooling
├── Query routing (read/write split)
├── Backend health monitoring
└── Failover signaling to applications (via the VIP)
```

Why this matters: If pgpool-II tried to manage PostgreSQL failover, you would have two systems fighting over who is primary. **Patroni is the single source of truth for PostgreSQL leadership. pgpool-II follows Patroni's lead.**

## The Watchdog and the Virtual IP

The pgpool-II **watchdog** runs on all 3 nodes. The members elect a **watchdog leader** (by priority). The watchdog leader:
- Owns the **floating VIP** (`192.168.122.200`)
- Monitors the other pgpool nodes' heartbeats (heartbeat lifecheck on UDP/TCP 9694 — must differ from `wd_port` 9000)
- If the watchdog leader dies, another member **takes over the VIP** within seconds

This means applications always have ONE address to connect to, and that address **never goes down** — as long as at least 2 of 3 pgpool nodes are alive.

## How Applications Connect

```
Application
    │
    ▼
┌────────────────────────────────────────────┐
│  pgpool-II VIP: 192.168.122.200:9999       │
│  (floats between db1, db2, db3 via watchdog)│
└────────────────────────────────────────────┘
    │
    ├──► Write queries ──► Current PostgreSQL Primary (detected via sr_check)
    │
    └──► Read queries  ──► Load balanced across Replicas (if load_balance_mode=on)
```

```bash
# From psql
psql -h 192.168.122.200 -p 9999 -U postgres -d postgres

# From an application
postgresql://postgres:***@192.168.122.200:9999/postgres
```

## Dual-Distro pgpool-II Packaging

The repo deploys pgpool-II on **both** distro families with OS-conditional config:

| Aspect | RHEL / CentOS / Stream 9 | Debian / Ubuntu |
|--------|--------------------------|-----------------|
| Package | `percona-pgpool-II-pg16` (4.7) | PGDG `pgpool2` 4.7.2 + `postgresql-16-pgpool2` |
| Config dir | `/etc/pgpool-II` | `/etc/pgpool2` |
| Service | `pgpool` | `pgpool2` |
| Watchdog config | inline in `pgpool.conf` | inline in `pgpool.conf` |
| Watchdog params | `heartbeat_hostnameN`, `heartbeat_portN`, `heartbeat_deviceN`, `wd_priority` (unindexed) | same 4.7 names, inline; `delegate_IP` (uppercase) |

> ⚠️ **Debian note:** pgpool-II is installed from **PGDG** (`apt.postgresql.org`) at **4.7.2** — the Percona repo ships no pgpool-II daemon for Debian. The playbooks add the PGDG repo, remove any old apt pin, and install `pgpool2` + `libpgpoolpcp3` + `postgresql-16-pgpool2` (the extension module) pinned to `4.7.2-1.pgdg*`. Do **not** install the native Debian `pgpool2` 4.3.5.

---

## Further Reading

- [Operations Guide](../operations/operations.md) — daily `pcp_*` commands
- [Resilience & Self-Healing](resilience.md) — watchdog hardening, quorum-gated VIP, active switchover notification