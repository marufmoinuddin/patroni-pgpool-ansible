# Repository Contents — What's Inside

> **Scope:** Layout of this repository, the playbook sequence, and the default values you should know before running anything.

---

## Directory Layout

```
patroni-pgpool-ansible/
├── site.yml                        ← Master playbook: imports playbooks/01→03, 05, 06, 08, 10 (07 PMM disabled by policy)
├── hosts.ini.example               ← Inventory template: 3 PG nodes + 1 backup (copy to hosts.ini)
├── ansible.cfg                     ← Ansible settings (root-based, roles_path, no sudo prompts)
├── README.md                       ← Entry point: abstract, quick start, improvement status
├── variables.yaml.example          ← All secrets + tunables (copy → variables.yaml, encrypt with ansible-vault)
├── playbooks/                      ← Numbered deployment playbooks (run via site.yml)
│   ├── 01_Install_Percona.yml       ← Repos, packages, prerequisites (purge guarded by fresh_install)
│   ├── 02_Configure_Etcd.yml       ← 3-node etcd cluster (optional TLS, quota auto-tuned)
│   ├── 03_Configure_Patroni.yml    ← PostgreSQL 16 + Patroni HA bootstrap (sync mode, failsafe, namespace)
│   ├── 05_Configure_Pgbackrest.yml ← pgBackRest server + client + scheduled backup timers
│   ├── 06_Configure_Cluster_Health.yml ← Self-heal + health monitor (lag/WAL/disk) + logrotate
│   ├── 07_Install_Pmm_Monitoring.yml ← PMM Server (Docker) + PMM Client (disabled by policy)
│   ├── 08_Apply_Sizing.yml         ← Hardware-derived sizing (kernel + Patroni DCS parameters)
│   ├── 09_Generate_TLS.yml         ← Local CA + etcd/Patroni certificates (optional, standalone)
│   └── 10_Deploy_HAProxy_PgBouncer.yml ← HAProxy :5000/:5001/:5002 + peered PgBouncer fleet + keepalived VIP
├── group_vars/all/                 ← Sizing inputs + computed formulas (auto-loaded; keep next to the inventory)
├── roles/pg_sizing/                 ← The sizing role used by 08 (tasks + Patroni DCS template)
├── files/                           ← Supporting scripts deployed by playbooks
│   └── (patroni_self_heal.sh / cluster_health.sh are written inline by 06)
├── tests/                          ← Test tooling and recorded evidence (see tests/README.md)
│   ├── README.md                   ← What each script does and how to run it
│   ├── sizing_selftest.yml         ← CI-blocking sizing test (fake hardware profiles, no cluster)
│   ├── sizing_test_inventory/      ← Static-fact inventory for the sizing self-test
│   ├── scripts/                    ← Canary writer/analyzer, split-brain probe, fault-injection harness
│   └── results/                    ← Recorded lab-campaign evidence (committed on purpose)
├── docs/                           ← All documentation (see docs/README.md for the index)
│   ├── README.md                   ← Documentation index/TOC
│   ├── postgresql-ha-patroni-pgpool-complete-guide.md ← Full narrative guide
│   ├── telco-grade-improvement-plan.md ← The phased roadmap this repo implements
│   ├── audits/                     ← Point-in-time audits and their remediation status
│   ├── assets/charts/              ← AntV G2 v5 visualizations of validation results
│   ├── getting-started/ · concepts/ · deployment/ · operations/
│   ├── solutions/ · troubleshooting/ · reference/
└── .github/workflows/ci.yml        ← CI: syntax-check, yamllint, shellcheck, sizing self-test (+ advisory ansible-lint)
```

> 💡 **Design choice:** every config file is written **inline** in the playbooks (via `copy: content: |`) — no `templates/` directory for the cluster configs. This makes each playbook fully self-contained: you see the exact config being deployed without opening another file. (The sizing role is the exception: its DCS template lives in `roles/pg_sizing/templates/`.)

> ⚠️ **Path sensitivity:** `group_vars/` must stay next to the inventory file (repo root) for Ansible to auto-load it, and the playbooks reference `../variables.yaml` and `../files/` — keep the root layout as shown.

## Playbook Sequence

| # | Playbook | What It Does (Plain English) |
|---|----------|------------------------------|
| 01 | `playbooks/01_Install_Percona.yml` | Adds the Percona repository, enables EPEL + CRB (RHEL), installs PostgreSQL 16, Patroni, etcd, pgBackRest, jq — and **purges any old/broken installs** so you start clean. On a host converted from the earlier stack it also stops, disables and purges any legacy `pgpool2`/`libpgpool2` packages (roadmap R3). |
| 02 | `playbooks/02_Configure_Etcd.yml` | Writes the etcd config on all 3 nodes, starts etcd, and verifies quorum. **Never wipes etcd data on re-runs** — the destructive wipe happens only when `etcd_force_reset: true` (fresh bootstrap / DR restore). |
| 03 | `playbooks/03_Configure_Patroni.yml` | Creates the PostgreSQL data directory, writes `patroni.yml` (the full HA config with pgtune-calculated parameters, watchdog, callbacks), installs the systemd unit with `ExecStartPre` waiting for etcd, **starts the primary first**, waits, then starts replicas — then verifies with `patronictl list`. |
| 10 | `playbooks/10_Deploy_HAProxy_PgBouncer.yml` | The access layer (roadmap R1): a peered PgBouncer `so_reuseport` fleet with a transaction pool on `:6432` and a session pool on `:6433` (per-instance budgets from the sizing role, `auth_query` instead of a plaintext `pool_passwd`, `max_packet_size` capped, `MemoryMax`, non-root), HAProxy on `:5000` (writes), `:5001` (reads from all nodes) and `:5002` (session), with `inter 1s fall 2` + `on-marked-down shutdown-sessions`, and keepalived floating `haproxy_vip_address` while tracking HAProxy health. **pgpool-II is not part of the stack** (roadmap R3 removed playbook 04). |
| 05 | `playbooks/05_Configure_Pgbackrest.yml` | Installs/connects pgBackRest on the backup node, exchanges SSH keys with all PG nodes (using `StrictHostKeyChecking accept-new` for non-interactive automation), writes `pgbackrest.conf` with stanza `maruf`, then **runs `stanza-create` and an initial `--type=full backup` automatically** (and prints the equivalent manual commands as a fallback). |
| 06 | `playbooks/06_Configure_Cluster_Health.yml` | Deploys two systemd timers: `patroni-self-heal.timer` (30s, restarts crashed local Patroni member) and `cluster-health.timer` (60s, checks etcd quorum, Patroni leader, access-layer units and the 5000/5001/5002/6432/6433 port contract, VIP presence). Logs to `/var/log/patroni/cluster_health.log`, writes Prometheus textfile metrics for PMM's node_exporter, fires `health_alert_command` on CRITICAL. Also deploys durable event log (`leader_events.log`) and monotonic Prometheus counters for every leader election, read-only leader event, and etcd quorum loss. |
| 07 | `playbooks/07_Install_Pmm_Monitoring.yml` | Pulls and runs the PMM Server Docker container on the backup node (cleans stale `pmm-data` volume first), opens the firewall for it, installs PMM Client on all 3 PG nodes (skips `pg_stat_monitor` on Debian where the package doesn't exist), and registers them with the server. **Disabled by policy — not imported by `site.yml`.** |

## Default Values You Should Know

| Setting | Value |
|---------|-------|
| Cluster scope (PostgreSQL name) | `maruf` |
| Patroni namespace | `percona_lab` |
| PostgreSQL version | 16 |
| Data directory | `/postgres/data/16/maruf` |
| etcd token | `PostgreSQL_HA_Cluster_1` |
| etcd data directory | `/var/lib/etcd` |
| **Floating VIP** | **`192.168.122.201`** — writes `:5000`, reads `:5001`, session `:5002` |
| VIP network interface | `eth0` (change if your NIC differs) |
| pgBackRest stanza | `maruf`, repo at `/postgres/pgbackup` |
| PMM Server URL | `https://192.168.122.153:443` |
| Patroni REST API | `:8008` on every node |
| PgBouncer pools | `:6432` transaction, `:6433` session (peered fleet) |

---

## Further Reading

- [Ansible Deployment](ansible.md) — run these playbooks
- [Manual Deployment](manual.md) — what each playbook automates, by hand
- [Validation](../operations/validation.md) — the stress-test evidence behind this repo