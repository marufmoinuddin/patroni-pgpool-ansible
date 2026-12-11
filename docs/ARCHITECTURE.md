# Architecture

> Components, data flow, responsibilities and the design decisions behind them.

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

    subgraph Ctl["Control node (Ansible) — not in the data path"]
        Build["site.yml: 01 → 02 → 03 → 04 → 07 → 09 → 05<br/>BUILD, once. 03 refuses to re-run"]
        Day2["playbooks 10–18 (R5), on demand<br/>converge · rolling update · reinit · PITR<br/>replace node / etcd · rotate certs · major upgrade"]
        Gate["Health gate (pg_cluster_facts)<br/>fails closed, before and after every node"]
        Day2 --> Gate
    end

    Build -.->|"first build"| Patroni
    Gate -.->|"REST GET /cluster"| Patroni
    Day2 -.->|"patronictl edit-config --apply<br/>(only keys that differ)"| Etcd
```

The control node never carries client traffic. `site.yml` builds a cluster once;
the day-2 playbooks change a running one and refuse to start unless the gate passes.
Each was run once on a 3-node Debian 12 lab clone; see the README "Status" for what that does not cover.

### Day-2: one node at a time (playbooks 10, 11, 16, 17)

```mermaid
flowchart LR
    A["Gate: 1 leader, members streaming,<br/>lag ≤ budget, sync standby, etcd quorum"] -->|pass| B["Next node<br/>(replicas first)"]
    A -->|fail| X["STOP — nothing changed<br/>on remaining nodes"]
    B --> C{"Is it<br/>the leader?"}
    C -->|yes| D["Planned switchover to a<br/>sync standby first"]
    C -->|no| E["Change the node<br/>(render / update / restart)"]
    D --> E
    E --> F["Wait until /replica?lag= is healthy"]
    F --> G["Gate again"]
    G -->|"more nodes"| B
    G -->|"all done; leader was last"| H["Done"]
    G -->|fail| X
```

## Module responsibilities

| Path | Responsibility | Notes |
|---|---|---|
| `site.yml` | Deploy order for everything | Order is load-bearing — see comment in file |
| `playbooks/01_Install_Percona.yml` | Repos, packages, prerequisites | Purges only when `fresh_install: true` |
| `playbooks/02_Configure_Etcd.yml` | etcd cluster + quorum check | Never wipes data unless `etcd_force_reset: true` |
| `playbooks/03_Configure_Patroni.yml` | PostgreSQL + Patroni bootstrap | **Bootstrap only** — refuses to re-run on an existing cluster |
| `playbooks/04_Configure_Pgbackrest.yml` | pgBackRest repo + stanza + timers | Needs a `pg_backrest` inventory group |
| `playbooks/05_Configure_Cluster_Health.yml` | Self-heal timer + health monitor | Runs **last**; checks access-layer units/ports |
| `playbooks/06_Install_Pmm_Monitoring.yml` | PMM server/client | **Commented out of `site.yml` by policy** |
| `playbooks/07_Apply_Sizing.yml` | Applies `roles/pg_sizing` output to DCS + kernel | Computed, not hand-tuned |
| `playbooks/08_Generate_TLS.yml` | Local CA + etcd/Patroni certs | Standalone, optional |
| `playbooks/09_Deploy_HAProxy_PgBouncer.yml` | The access layer | Port contract + hardening live here |
| `playbooks/10_Converge_Patroni.yml` … `18_Rollback_Major.yml` | **Day-2 lifecycle** (R5): converge, rolling minor update, reinit, PITR restore, node/etcd replacement, cert rotation, major upgrade + rollback | Run on demand, **never imported by `site.yml`**; all gated by the health check. Each exercised once on a lab clone (2026-12-10/11); see the README "Status" for the limits |
| `roles/pg_sizing/` | Derives every tunable from CPU/RAM facts; renders the single sized-parameter fragment; reports DCS drift | Refuses unsafe results |
| `roles/patroni_config/` | The one `patroni.yml` template + state-based DCS apply, used by `03` (bootstrap) and `10` (converge) | Excludes archive settings owned by `04` |
| `roles/pg_cluster_facts/` | Read-only cluster discovery and the **fail-closed health gate** | Every day-2 playbook calls it before and after each node |
| `roles/pg_lifecycle/` | Shared day-2 steps: ordering, switchover-away, readiness wait, etcd member swap, access-layer package update | |
| `group_vars/all/sizing.yml` | The formulas | **DO NOT EDIT** — override per-group |
| `group_vars/all/sizing_inputs.yml` | Workload inputs | The knobs you actually change |

## Data models

There is **no application schema or migration system** in this repo — it provisions
infrastructure, not tables. The only database objects created are:

- `pgbouncer.get_auth(p_user)` — a `SECURITY DEFINER` function so PgBouncer can
  authenticate via `auth_query` without a plaintext `pool_passwd`
  (`playbooks/09_Deploy_HAProxy_PgBouncer.yml`).
- Monitoring/role users: `postgres`, `replicator`, `admin`, `percona`, `pgbouncer_auth`,
  and (if PMM is enabled) `pmm` — declared under `bootstrap.dcs.users` in playbook 03.

**The cluster's "model" is its role set**, held in the Patroni DCS:

| Concept | Where it lives |
|---|---|
| Leader lock | etcd key `/<namespace>/<scope>/leader` |
| Cluster config (max_connections, sync mode…) | etcd key `/<namespace>/<scope>/config` |
| Per-member state (role, timeline, LSN) | etcd keys under `/<namespace>/<scope>/members/` |
| Sizing → PostgreSQL parameters | Written to DCS by playbook 07 (and re-checked by 10) via `patronictl edit-config --apply`, only when the live value differs |
| `bootstrap.dcs` in `patroni.yml` | Read **once**, at cluster initialisation. Later changes only reach a running cluster through the DCS — which is why `10` exists |

## External integrations

| Service | Protocol / port | Used by | Required? |
|---|---|---|---|
| Percona apt/yum repo | HTTPS | `01` (PostgreSQL 16, Patroni, pgBackRest) | Yes |
| PGDG apt repo (`apt.postgresql.org`) | HTTPS | `09` (PgBouncer ≥1.19 for `[peers]`) | Debian only |
| Patroni REST API | HTTP(S) `:8008` | HAProxy health checks, `patronictl`, health monitor | Yes |
| etcd client API | `:2379` (TLS optional) | Patroni, health monitor | Yes |
| Docker / PMM | `:443` | `06` only | No (disabled) |

## Important design decisions


1. **Access layer = HAProxy + PgBouncer, not pgpool-II.** pgpool's per-connection process
   model caps vertical scale and has no transaction-level multiplexing. Measured on the lab:
   HAProxy's 1 s health checks gave a 0.41 s worst client-visible write gap over 50 hard-crash
   failovers. pgpool-II was removed from this repository and `tests/r3_decommission_selftest.yml`
   keeps it gone.
2. **`synchronous_mode: quorum`, not FIRST-1.** A measured A/B showed quorum wins the latency
   tail (p99.9 -43%) and keeps accepting writes when one standby dies.
3. **Day-2 changes go through new gated playbooks, not through `03`.** `03` stays bootstrap-only
   with its refusal guard; `10`-`18` run on demand, change one node at a time (replicas first,
   leader last via switchover) and stop if the health gate fails. Bootstrap and converge share
   one template and one sizing fragment, so they cannot disagree.
4. **Major upgrade = `pg_upgrade --link` with a mandatory backup**, because the design has no
   spare hardware for a logical-replication cutover. Run once on a lab clone (PostgreSQL 16 to 17,
   plus the rollback path); PostgreSQL 18 was only exercised as far as the failure path.

Other decisions:

- **VIP follows HAProxy, not database leadership** — so a DB failover does not disturb
  client routing, and a hung HAProxy *is* detected.
- **Sizing is computed, never hand-tuned** — survives reboots because it is pushed
  through the DCS; the role refuses unsafe results rather than overrunning the DB.
- **The access layer must survive a reboot** — `/run` is tmpfs, hence
  `RuntimeDirectory=pgbouncer/%i` (a real bug found by a soak, not by review).
