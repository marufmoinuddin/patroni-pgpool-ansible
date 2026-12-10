# Patroni + PostgreSQL + HAProxy + PgBouncer High Availability Cluster

> **Automated, validated, 3-node HA PostgreSQL 16** (with pgBackRest; PMM optional and disabled by policy) on CentOS Stream 9 / RHEL 9 and Debian 12 / Ubuntu — deployed with Ansible or by hand.
>
> **Stack:** Patroni + etcd + **HAProxy + PgBouncer**. pgpool-II is no longer part of the deployment (roadmap R3 removed it; see [Architecture Roadmap](docs/architecture-roadmap.md)).

## Abstract

This repository deploys a **production-grade, 3-node high-availability PostgreSQL 16 cluster** on CentOS Stream 9 (RHEL-family) and Debian 12 Bookworm (Debian-family) VMs using:

- **Percona Distribution for PostgreSQL 16** — the database engine
- **Patroni** — the "brain" that watches the cluster and fails over automatically
- **etcd** — the distributed consensus store that holds the leader lock
- **HAProxy + keepalived** — the access plane: one Virtual IP (VIP) for clients, three deliberate ports
  - `:5000` writes (Patroni `/primary` health check), `:5001` reads across all nodes (`/read-only`), `:5002` session-pool traffic
  - `inter 1s fall 2` with `on-marked-down shutdown-sessions`, so a demoted leader stops receiving writes fast
- **PgBouncer (peered fleet)** — transaction pool `:6432` and session pool `:6433` on every node, `auth_query` instead of a plaintext `pool_passwd`, `so_reuseport` with peering so cancel requests reach the owning process
- **pgBackRest** — backup & point-in-time recovery
- **PMM** (Percona Monitoring & Management) — dashboards and alerts (**optional, disabled by policy** — playbook 07 is commented out in `site.yml`; see below)

You can deploy everything **automatically with Ansible** (recommended), or **step-by-step by hand** (great for learning exactly what is happening under the hood). Both paths are documented.

> **This architecture has been stress-tested with real fault injection.** 5 consecutive power-loss failovers, an asymmetric network partition test that uncovered and fixed a Patroni `archive-get` hang, a cascading failure test that identified etcd as a write-availability SPOF, and a switchover detection gap (~4 min) that was **fixed and measured** (active `on_role_change` callback + `sr_check_period = 3` → **~3–4 s write-availability gap**, 999/999 confirmed writes survived, 0 lost, no split-brain). See [Validation](docs/operations/validation.md) and [Failure Testing](docs/troubleshooting/failover-testing.md) for the full evidence.

---

## Documentation

The docs live in `docs/`, organized by topic and indexed in [docs/README.md](docs/README.md):

| Topic | Document |
|-------|----------|
| **Full index** | [Documentation Index](docs/README.md) |
| **Getting started** | [Quick Start](docs/getting-started/quick-start.md) · [Server Planning](docs/deployment/server-planning.md) |
| **Architecture & concepts** | [Architecture](docs/concepts/architecture.md) · [HA Concepts](docs/concepts/ha-fundamentals.md) · [Patroni Internals](docs/concepts/patroni-internals.md) · [pgpool-II](docs/concepts/pgpool.md) |
| **Deployment** | [Ansible (auto)](docs/deployment/ansible.md) · [Manual (by hand)](docs/deployment/manual.md) · [Repository Contents](docs/deployment/repository-contents.md) |
| **Operations** | [Daily Commands](docs/operations/operations.md) · [Validation](docs/operations/validation.md) · [Resilience](docs/concepts/resilience.md) · [Security](docs/operations/security.md) · [Production Recommendations](docs/operations/production-recommendations.md) |
| **Troubleshooting** | [Common Issues](docs/troubleshooting/troubleshooting.md) · [Failure Testing](docs/troubleshooting/failover-testing.md) · [Step 6 Report](docs/solutions/failover-test-report.md) |
| **Decision guides** | See below |
| **Improvement plan** | [Telco-Grade Patroni Cluster Improvement Plan](docs/telco-grade-improvement-plan.md) |
| **Next-gen roadmap** | [Architecture Roadmap](docs/architecture-roadmap.md) — the access-layer decision (PgDog / HAProxy+PgBouncer / pgpool) and the migration plan |
| **References** | [External References](docs/reference/external-references.md) |

### Decision Guides

| Document | When to read it |
|----------|-----------------|
| [Patroni + pgpool-II vs Standalone pgpool-II](docs/solutions/patroni-pgpool-vs-standalone-pgpool.md) | Evaluating whether you need Patroni or can run pgpool alone |
| [Patroni + pgpool-II vs Patroni + HAProxy + PgBouncer](docs/solutions/patroni-pgpool-vs-haproxy-pgbouncer.md) | Choosing your access layer (pgpool all-in-one vs HAProxy + PgBouncer) |
| [Preferred Primary Node](docs/solutions/preferred-primary-node.md) | Configuring `failover_priority` so db1 is always preferred |
| [Patroni Promotion Mechanism](docs/solutions/patroni-promotion-mechanism.md) | Deep dive on how failover actually works (leader lock, timeline, lag) |

---

## Quick Start

```bash
# 1. Clone
git clone https://github.com/marufmoinuddin/patroni-pgpool-ansible.git
cd patroni-pgpool-ansible

# 2. Configure
cp hosts.ini.example hosts.ini        # → edit IPs
cp variables.yaml.example variables.yaml  # → fill in passwords
ansible-vault encrypt variables.yaml  # → recommended

# 3. Deploy (takes ~10-15 minutes)
ansible-playbook -i hosts site.yml --ask-vault-pass

# 4. Verify
patronictl -c /etc/patroni/patroni.yml list
psql -h 192.168.122.201 -p 5000 -U postgres -d postgres -c "SELECT 1;"   # writes
psql -h 192.168.122.201 -p 5001 -U postgres -d postgres -c "SELECT 1;"   # reads
```

That's it. The cluster is up: apps connect to the **VIP** (`192.168.122.201`) and never touch individual nodes. If the primary dies, Patroni + etcd elect a new one automatically; HAProxy's health checks move writes to the new primary (`inter 1s fall 2`); keepalived floats the VIP to a surviving HAProxy, independently of database leadership.
See the full [Quick Start guide](docs/getting-started/quick-start.md) for prerequisites, inventory, variables, and the post-deployment checklist.

---

## Architecture at a Glance

```
App → VIP 192.168.122.201 (keepalived: follows HAProxy health, NOT DB leadership)
        ↓
   HAProxy  :5000 writes → :5001 reads (all 3) → :5002 session
        ↓
   PgBouncer fleet  :6432 transaction  :6433 session   (peered, one process per core)
        ↓
   PostgreSQL Primary/Replicas (3 nodes) ← Patroni (leader election via etcd)
        ← etcd (3 nodes, Raft consensus, leader lock)
        ↘ VIP floats between the three HAProxy nodes via VRRP

Backup node (.153): pgBackRest (PMM Server Docker container is optional and disabled by policy)
```

**Patroni owns the data plane** — which node is primary, replication, failover, slots, config.
**HAProxy + PgBouncer own the access plane** — where clients connect, connection multiplexing, the port contract, and the VIP.

---

## Telco-Grade Improvements (implemented)

The [Telco-Grade Patroni Cluster Improvement Plan](docs/telco-grade-improvement-plan.md) is a phased roadmap to a design you can defend for high-volume, low-tolerance workloads. The following phases are implemented in this repository; each is variable-driven and documented in `variables.yaml.example`:

| Plan phase | What changed | Where |
|------------|--------------|-------|
| **1 — Dedicated, secured etcd** | Optional TLS (server/peer/client certs, client-cert auth) for etcd, etcdctl, Patroni and the health monitor; auto-compaction, backend quota, heartbeat/election tuning. Dedicated `[etcd_nodes]` group was already supported. | `playbooks/02_Configure_Etcd.yml`, `playbooks/03_Configure_Patroni.yml`, `playbooks/06_Configure_Cluster_Health.yml` |
| **2 — Patroni tuning, sync replication, failsafe** | `ttl 20 / loop_wait 5 / retry_timeout 5`; `synchronous_mode` with 1 sync standby; `failsafe_mode`; `max_slot_wal_keep_size`; watchdog device restricted to `postgres` mode `0600` (was world-writable `0666`); optional REST API auth/TLS/allowlist. | `playbooks/03_Configure_Patroni.yml` |
| **4 — PostgreSQL and OS tuning** | `pg_sizing` role computes every value from Ansible CPU/RAM/WAL-volume facts (smallest node wins for cluster-wide settings), refuses unsafe results, applies kernel settings (hugepages, dirty writeback) and pushes parameters to the Patroni DCS. **Auto-tuning algorithm also covers the access layer**: PgBouncer instance count and pool sizes are derived at setup from CPU and the connection budget, and PostgreSQL `max_connections` / `work_mem` derive from the same CPU-derived budget (PgBouncer multiplexes clients, so client count no longer inflates server connections); etcd's backend quota scales with the etcd host's RAM. | `roles/pg_sizing/`, `group_vars/all/sizing*.yml`, `playbooks/08_Apply_Sizing.yml`, `02/03/10` playbooks |
| **5 — Security hardening (config side)** | Hardened `pg_hba`: the `trust` replication rule and `0.0.0.0/0` catch-alls are gone, replaced by subnet-scoped `scram-sha-256` rules (`pg_hba_subnets`); optional `ssl=on` with `hostssl` rules. | `playbooks/03_Configure_Patroni.yml` |
| **6 — Backup** | `repo1-retention-full=2` (was 1) + diff retention; async archiving with a bounded push queue; optional AES-256-CBC encryption; optional offsite S3 `repo2`; `pgbackrest check` after stanza creation. | `playbooks/05_Configure_Pgbackrest.yml` |
| **7 — Observability** | Canary writer (lost-commit + write-gap measurement), canary analyzer, and split-brain probe for every failover test. | `tests/scripts/canary_writer.sh`, `tests/scripts/canary_analyze.sh`, `tests/scripts/splitbrain_probe.sh` |

**Phase 3 (replacing pgpool-II with HAProxy + PgBouncer) is now the default** — built, validated on a 3-node lab and cut over; see [Architecture Roadmap](docs/architecture-roadmap.md) R1/R3 and [the access-layer validation runbook](docs/operations/r1-access-layer-validation.md). Phases 0, 8 and 12 (requirements sheet, baseline, chaos campaign, pilot) are lab work — use the canary/probe scripts above and the existing [tests/](tests) harness for them.

**Sizing note:** `playbooks/03_Configure_Patroni.yml` bootstraps with its own pgtune-style values; run `playbooks/08_Apply_Sizing.yml` afterwards to replace them with the fact-derived sizing (it applies through the DCS, so it survives reboots). Restart-pending parameters must then be rolled one node at a time (`patronictl restart <scope> <member> --pending`, replicas first).

**Auto-tuning algorithm** (single source of truth in [group_vars/all/sizing.yml](group_vars/all/sizing.yml)): at setup, Ansible facts (CPU cores, RAM, WAL volume, storage class) plus two workload inputs (`pg_pool_per_core`, `pg_pool_count`) drive every tunable in the stack:

```
budget    B_eff = max(pg_pool_per_core x cores, 8)     # PgBouncer multiplexes clients
postgres  max_connections = B_eff + 50 (min 100)
          work_mem = clamp((RAM - shared_buffers) x 0.2 / (B_eff x 3), 4, 256) MB
          shared_buffers / cache / parallelism / WAL sizes from cores + RAM + WAL volume
pooler    pgbouncer instances = clamp(cores / 8, 1, 4)
          default_pool_size = max(B_eff / (pg_pool_count x instances x 1.25), 4)
          reserve_pool_size = max(default / 4, 2)
haproxy   maxconn = clamp(40% of RAM / 64, ...)
kernel    hugepages from shared_buffers, dirty writeback from RAM
etcd      backend quota = clamp(25% of host RAM, 2-8 GiB)
guards    fail the run on: mixed hardware (>10%), access-layer demand
          > max_connections - 30, memory > 80% RAM
```

Raise `pg_pool_per_core` and PostgreSQL `max_connections` follows while `work_mem` shrinks; shrink the hardware and the guard rails fail the run with a message telling you which input to lower, instead of silently overrunning the database. Patroni timing (`ttl`/`loop_wait`/`retry_timeout`) is deliberately **not** hardware-scaled — it is network-bound (plan section 6); Patroni itself is tuned through the PostgreSQL parameters the algorithm pushes to the DCS. Verify any change with `tests/sizing_selftest.yml` (three hardware profiles + reconciliation, no cluster needed).

---

## Audit Remediation (2026-12-09)

The [production-focused audit](docs/audits/patroni-pgpool-ansible-audit-2026-12-09.md) found the repository NO-GO for telco production as-is. The validated findings are remediated as follows.

> **Historical note:** rows below that mention pgpool-II describe fixes made while pgpool was still in the stack. Roadmap R3 has since removed pgpool entirely (playbook 04, the watchdog/PCP config, the `on_role_change` callback script and the pgpool superuser), so those rows are the audit record, not the current design.

| Audit finding | Remediation |
|---------------|-------------|
| **C1/C2/C4** — re-running `site.yml` destroys the cluster and backups | All purge/wipe sections in 01/03/05 are guarded behind `fresh_install: true` (default **false** — re-runs are safe; fresh VMs deploy normally). 03 fails fast with guidance if an existing cluster is detected without the flag. The pgBackRest repository is never deleted by automation. |
| **C3** — `dcs_namespace` is not a Patroni parameter; DCS cleanup was a no-op | patroni.yml now renders the real `namespace:` key, so DCS keys match the cleanup path. Clusters bootstrapped before the fix keep their keys under `/service/<scope>`. |
| **H3** — `master_slave_mode`/`master_slave_sub_mode`/`wd_quorum_exit`/`pgpool_watchdog.conf` do not exist in pgpool-II 4.7 | `backend_clustering_mode = streaming_replication` set explicitly; phantom parameters and the dead `pgpool_watchdog.conf` file removed; docs corrected (split-brain VIP protection comes from the watchdog quorum resigning the delegate_ip). |
| **H4** — Debian VIP never comes up (pgpool runs as postgres; `ip addr add` needs root) | `if_up_cmd`/`if_down_cmd`/`arping_cmd` are sudo-prefixed on Debian (the sudoers grant already existed); `heartbeat_device` left empty when non-root. |
| **H5** — world-readable secrets | patroni.yml `0600`, pgpool.conf `0640`, password-bearing SQL temp files `0600` and removed after use. |
| **H9** — sr_check user cannot read `pg_stat_replication` | `GRANT pg_monitor` added to the health-check user creation. |
| **M1** — watchdog heartbeat unauthenticated | A strong `wd_authkey` is auto-generated on first deploy and reused on re-runs when unset. |
| **M2** — archive enablement could fail silently | `ignore_errors` removed; `archive_mode`/`archive_command` verified after the restart. |
| **M3** — transient backend errors escalated to node detach | `failover_on_backend_error = off` (Patroni is the sole failover authority). |
| **H10** — no scheduled backups | systemd timers: weekly full, daily differential, weekly archive-chain check (all `Persistent=true`). |
| **E.53** — logs append forever | logrotate (weekly, 8 rotations) for `/var/log/patroni` and pgpool callback logs. |
| **E.56** — no lag/WAL/disk alerting | The health monitor now checks replication lag, `pg_wal` growth and data-filesystem usage, with thresholds (`health_max_lag_sec`, `health_max_wal_mb`, `health_disk_critical_pct`) and Prometheus metrics. |
| **H6** — pgpool ran as root on RHEL | pgpool runs as `postgres` on **all** distros (systemd override + `RuntimeDirectory`), VIP commands go through the sudoers grant, `CAP_DAC_OVERRIDE` dropped. |
| **H1/H2** — TLS machinery existed but was hard to use | `playbooks/09_Generate_TLS.yml` creates a local CA and issues etcd server/peer/client + Patroni REST certificates, then distributes them — enabling `etcd_tls`/`patroni_restapi_tls` is one command plus two variables. The health monitor's REST probe follows the auth/TLS settings. |
| **M4/M5** — failover window padding | `failover.sh` polls at 2s granularity (same 50s ceiling); `primary_start_timeout: 60` (was the 300s upstream default). |
| **P2 #22** — no CI | GitHub Actions workflow: blocking syntax-check, yamllint, shellcheck and the sizing self-test; ansible-lint runs advisory with an **honest** ruleset (no skip_list gaming — the lint debt stays visible until paid down). |
| **Roadmap R1 build** | `playbooks/10_Deploy_HAProxy_PgBouncer.yml` deploys the access layer: a peered PgBouncer so_reuseport fleet (:6432 transaction / :6433 session — `max_packet_size` capped, `MemoryMax`, non-root, auth_query instead of plaintext pool_passwd), HAProxy :5000/:5001/:5002 with `inter 1s fall 2` + `shutdown-sessions`, and a keepalived VIP tracking HAProxy health — all sized by the auto-tuning algorithm. |
| **Roadmap R3** — pgpool decommissioned | Playbook 04, `pgpool_role_signal.sh` + its `on_role_change` callback, the pgpool superuser, the watchdog/PCP health checks and every `pgpool_*` / `pcp_*` / `wd_*` variable are gone; `site.yml` deploys 10 instead, and the sizing algorithm no longer reconciles `max_connections` with pgpool's worst case (so `max_connections` drops to the plan's 100/100/242 and `work_mem` rises). |
| **Roadmap R4** — CI that deploys | `tests/integration/` renders the **real** configs out of playbook 10 and runs them in containers (`psql -> haproxy -> pgbouncer -> postgres`), asserting auth_query/userlist wiring, pool modes, the 6432/6433 port contract, the `max_packet_size` ceiling and peer parsing — 17 checks, mutation-tested, one CI job. |

Still open (tracked for the next pass): the ansible-lint backlog (293 → 115 findings after `ansible-lint --fix`; what remains is `ignore-errors` 27, `no-changed-when` 14, `run-once` 13, `name`/`var-naming` 15, `risky-*` 13, `yaml` 31 — judgment calls that need to be made per task, not auto-fixed), runtime validation of the TLS paths on a staging cluster, and the R4 scheduled 3-node lab run with the canary writer (the container integration test covers deploy-level wiring on every PR; the lab gates for failover timing stay manual).

---

## License

MIT — Adapted from Percona reference architectures and the community HA patterns for PostgreSQL.