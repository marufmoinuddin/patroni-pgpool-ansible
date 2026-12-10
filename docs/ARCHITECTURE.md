# Architecture

> **For agents.** Compact reference: components, data flow, responsibilities, decisions.
> For narrative depth see [concepts/architecture.md](concepts/architecture.md); for the
> rationale and migration plan see [architecture-roadmap.md](architecture-roadmap.md).

## System overview

A 3-node PostgreSQL 16 HA cluster, deployed by Ansible onto Debian/Ubuntu or
RHEL/CentOS Stream 9. Two planes that fail independently:

- **Data plane** — Patroni + etcd decide which node is primary and drive failover.
- **Access plane** — HAProxy + PgBouncer + keepalived give clients one VIP and a
  deliberate port contract.

The access plane asks the data plane a question every second (`GET /primary` on the
Patroni REST API) but never takes part in leadership. That separation is the core
design decision.

```mermaid
flowchart TD
    App["Client applications"] -->|"VIP 192.168.122.201<br/>:5000 writes · :5001 reads · :5002 session"| HAProxy

    subgraph Access["Access plane (on every node)"]
        HAProxy["HAProxy<br/>:5000 / :5001 / :5002<br/>inter 1s fall 2<br/>on-marked-down shutdown-sessions"]
        PgB["PgBouncer fleet (peered, so_reuseport)<br/>:6432 transaction · :6433 session<br/>auth_query → PostgreSQL"]
        KA["keepalived<br/>floats VIP on HAProxy health"]
        HAProxy --> PgB
        KA -.->|"VRRP, tracks HAProxy not DB role"| HAProxy
    end

    PgB --> PG

    subgraph Data["Data plane"]
        PG["PostgreSQL 16<br/>primary + 2 replicas"]
        Patroni["Patroni (on every node)<br/>REST :8008"]
        Etcd["etcd ×3<br/>:2379 client · :2380 peer<br/>leader lock, DCS config"]
        PG --- Patroni
        Patroni --> Etcd
    end

    HAProxy -.->|"health check GET /primary"| Patroni
    PG -->|"WAL archive"| PgBR
    PgBR["pgBackRest<br/>backup node .153<br/>full/diff + PITR"]
    PMM["PMM (optional,<br/>DISABLED by policy)"]
```

## Module responsibilities

| Path | Responsibility | Notes |
|---|---|---|
| `site.yml` | Deploy order for everything | Order is load-bearing — see comment in file |
| `playbooks/01_Install_Percona.yml` | Repos, packages, prerequisites | Purges only when `fresh_install: true` |
| `playbooks/02_Configure_Etcd.yml` | etcd cluster + quorum check | Never wipes data unless `etcd_force_reset: true` |
| `playbooks/03_Configure_Patroni.yml` | PostgreSQL + Patroni bootstrap | **Bootstrap only** — refuses to re-run on an existing cluster |
| `playbooks/05_Configure_Pgbackrest.yml` | pgBackRest repo + stanza + timers | Needs a `pg_backrest` inventory group |
| `playbooks/06_Configure_Cluster_Health.yml` | Self-heal timer + health monitor | Runs **last**; checks access-layer units/ports |
| `playbooks/07_Install_Pmm_Monitoring.yml` | PMM server/client | **Commented out of `site.yml` by policy** |
| `playbooks/08_Apply_Sizing.yml` | Applies `roles/pg_sizing` output to DCS + kernel | Computed, not hand-tuned |
| `playbooks/09_Generate_TLS.yml` | Local CA + etcd/Patroni certs | Standalone, optional |
| `playbooks/10_Deploy_HAProxy_PgBouncer.yml` | The access layer | Port contract + hardening live here |
| `roles/pg_sizing/` | Derives every tunable from CPU/RAM facts | Refuses unsafe results |
| `group_vars/all/sizing.yml` | The formulas | **DO NOT EDIT** — override per-group |
| `group_vars/all/sizing_inputs.yml` | Workload inputs | The knobs you actually change |
| `tests/` | Cluster-free suites + lab harness | See [tests/README.md](../tests/README.md) |

## Data models

There is **no application schema or migration system** in this repo — it provisions
infrastructure, not tables. The only database objects created are:

- `pgbouncer.get_auth(p_user)` — a `SECURITY DEFINER` function so PgBouncer can
  authenticate via `auth_query` without a plaintext `pool_passwd`
  (`playbooks/10_Deploy_HAProxy_PgBouncer.yml`).
- Monitoring/role users: `postgres`, `replicator`, `admin`, `percona`, `pgbouncer_auth`,
  and (if PMM is enabled) `pmm` — declared under `bootstrap.dcs.users` in playbook 03.

**The cluster's "model" is its role set**, held in the Patroni DCS:

| Concept | Where it lives |
|---|---|
| Leader lock | etcd key `/<namespace>/<scope>/leader` |
| Cluster config (max_connections, sync mode…) | etcd key `/<namespace>/<scope>/config` |
| Per-member state (role, timeline, LSN) | etcd keys under `/<namespace>/<scope>/members/` |
| Sizing → PostgreSQL parameters | Written to DCS by playbook 08 via `patronictl edit-config` |

## External integrations

| Service | Protocol / port | Used by | Required? |
|---|---|---|---|
| Percona apt/yum repo | HTTPS | `01` (PostgreSQL 16, Patroni, pgBackRest) | Yes |
| PGDG apt repo (`apt.postgresql.org`) | HTTPS | `10` (PgBouncer ≥1.19 for `[peers]`) | Debian only |
| Patroni REST API | HTTP(S) `:8008` | HAProxy health checks, `patronictl`, health monitor | Yes |
| etcd client API | `:2379` (TLS optional) | Patroni, health monitor | Yes |
| Docker / PMM | `:443` | `07` only | No (disabled) |

## Important design decisions

Both are recorded as ADRs in [decisions/](decisions/) with the evidence that drove them:

1. **Access layer = HAProxy + PgBouncer, not pgpool-II.** pgpool's per-connection
   process model caps vertical scale and has no transaction-level multiplexing; the
   comparison is in [solutions/patroni-pgpool-vs-haproxy-pgbouncer.md](solutions/patroni-pgpool-vs-haproxy-pgbouncer.md).
   R3 then removed pgpool entirely, and `tests/r3_decommission_selftest.yml` keeps it gone.
2. **`synchronous_mode: quorum`, not FIRST-1.** Measured A/B showed quorum wins the
   latency tail (p99.9 −43%) and keeps accepting writes when one standby dies.
   See [operations/r1-access-layer-validation.md](operations/r1-access-layer-validation.md) §4.4.

Other decisions with rationale discoverable in-repo:

- **VIP follows HAProxy, not database leadership** — so a DB failover does not disturb
  client routing, and a hung HAProxy *is* detected (roadmap §6.3).
- **Sizing is computed, never hand-tuned** — survives reboots because it is pushed
  through the DCS; the role refuses unsafe results rather than overrunning the DB.
- **The access layer must survive a reboot** — `/run` is tmpfs, hence
  `RuntimeDirectory=pgbouncer/%i` (a real bug found by a soak, not by review).
