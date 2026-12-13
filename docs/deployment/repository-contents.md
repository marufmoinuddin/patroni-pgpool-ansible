# Repository Contents — What's Inside

> **Scope:** Layout of this repository, the playbook sequence, and the default values you should know before running anything.

---

## Directory Layout

```
patroni-pgpool-ansible/
├── site.yml                        ← Master playbook: imports 00 (autotune) then 01→06, 08 (07 PMM is optional)
├── hosts.ini.example               ← Inventory template: 3 PG nodes + 1 backup (copy to hosts)
├── ansible.cfg                     ← Ansible settings (root-based, roles_path, no sudo prompts)
├── README.md                       ← Entry point: abstract, quick start, improvement status
├── variables.yaml.example          ← All secrets + tunables (copy → variables.yaml, encrypt with ansible-vault)
├── playbooks/                      ← Numbered deployment playbooks (run via site.yml)
│   ├── 00_Autotune.yml             ← Measures every node, derives all PostgreSQL/Patroni/etcd/pgpool/kernel values once (.autotune/derived.json)
│   ├── 01_Install_Percona.yml       ← Repos, packages, prerequisites (purge guarded by fresh_install)
│   ├── 02_Configure_Etcd.yml       ← 3-node etcd cluster (optional TLS, quota auto-tuned)
│   ├── 03_Configure_Patroni.yml    ← PostgreSQL 16 + Patroni HA bootstrap (sync mode, failsafe, namespace)
│   ├── 04_Configure_Pgpool.yml    ← pgpool-II 4.7 + Watchdog + VIP (OS-conditional, non-root, auto-tuned pools)
│   ├── 05_Configure_Pgbackrest.yml ← pgBackRest server + client + scheduled backup timers
│   ├── 06_Configure_Cluster_Health.yml ← Self-heal + health monitor (lag/WAL/disk) + logrotate
│   ├── 07_Install_Pmm_Monitoring.yml ← PMM Server (Docker) + PMM Client (optional)
│   ├── 08_Apply_Sizing.yml         ← Read-only sizing check: re-measures, DCS drift, pool input, cert expiry (no changes)
│   ├── 09_Generate_TLS.yml         ← Local CA + etcd/Patroni certificates (optional, standalone)
│   └── Optional_Configure_Switchover_Signal.yml ← Day-2: on_role_change callback on a live cluster
├── filter_plugins/pg_autotune.py   ← The calculator: pure Python, formulas in one place (formula version recorded)
├── tools/pg_autotune.py            ← Same calculator by hand: facts JSON in, derived JSON out (manual Step 0)
├── files/pg_config_drift.py        ← Report-only drift check, live DCS vs derived values (daily timer from play 06)
├── files/pgbackrest_restore_test.sh← Weekly verify (backup node) and scratch restore (DB nodes), timers from play 05
├── tests/test_pg_autotune.py       ← Calculator unit tests (python -m unittest discover -s tests)
├── tests/test_pg_autotune_fuzz.py  ← Randomised invariant tests for the calculator
├── tests/test_render_templates.py  ← Renders patroni.yml / pgpool.conf / pgbackrest.conf offline and checks them
├── tests/sizing_selftest.yml       ← Calculator self-test on three fake hardware profiles (ansible-playbook tests/sizing_selftest.yml)
├── tests/lab/                      ← RUNBOOK.md and scripts YOU use on the 3-VM lab (preflight.sh, p8_verify.sh, measure_estimates.sh)
├── tests/scripts/                  ← Canary writer/analyzer, split-brain probe and load simulator for failover tests
├── .github/workflows/ci.yml        ← Offline CI (ansible-core 2.16 and latest): syntax-check, unit/render/fuzz tests, self-test, shellcheck; lint advisory
├── LICENSE                         ← MIT
├── group_vars/all/                 ← autotune_file location, pool pairs and overrides (keep next to the inventory)
├── roles/pg_sizing/                ← kernel.yml (applied by 03 before start) and check.yml (read-only, used by 08)
├── files/                           ← Supporting scripts deployed by playbooks
│   └── pgpool_role_signal.sh        ← Patroni callback for active switchover notification
├── docs/                           ← All documentation (see docs/README.md for the index)
│   ├── README.md                   ← Documentation index/TOC
│   ├── getting-started/ · concepts/ (incl. architecture.svg, architecture-overview.png, social-preview.svg/.png, authentication.md, choosing-a-design.md) · deployment/ · operations/ (incl. runbooks.md) · limitations.md
│   ├── evidence/                   ← Lab summaries behind the measured numbers (two labs, two designs)
│   └── troubleshooting/
└── .github/workflows/ci.yml        ← CI: syntax-check, unit/render/fuzz tests, self-test, shellcheck (yamllint and ansible-lint advisory)
```

> 💡 **Design choice:** every config file is written **inline** in the playbooks (via `copy: content: |`) — no `templates/` directory for the cluster configs. This makes each playbook fully self-contained: you see the exact config being deployed without opening another file. (The `pg_sizing` role holds only read-only checks and the kernel settings; it has no templates.)

> ⚠️ **Path sensitivity:** `group_vars/` must stay next to the inventory file (repo root) for Ansible to auto-load it, and the playbooks reference `../variables.yaml` and `../files/` — keep the root layout as shown.

## Playbook Sequence

| # | Playbook | What It Does (Plain English) |
|---|----------|------------------------------|
| 01 | `playbooks/01_Install_Percona.yml` | Adds the Percona repository, enables EPEL + CRB (RHEL), installs PostgreSQL 16, Patroni, etcd, pgpool-II, pgBackRest, jq — and **purges any old/broken installs** so you start clean. On **Debian**: purges any old `pgpool2`/`libpgpool2` packages; pgpool-II 4.7 is installed later from PGDG in playbook 04. |
| 02 | `playbooks/02_Configure_Etcd.yml` | Writes the etcd config on all 3 nodes, starts etcd, and verifies quorum. **Never wipes etcd data on re-runs** — the destructive wipe happens only when `etcd_force_reset: true` (fresh bootstrap / DR restore). |
| 03 | `playbooks/03_Configure_Patroni.yml` | Creates the PostgreSQL data directory, writes `patroni.yml` (the full HA config with autotuned parameters from `.autotune/derived.json`, watchdog, callbacks), installs the systemd unit with `ExecStartPre` waiting for etcd, **starts the primary first**, waits, then starts replicas — then verifies with `patronictl list`. |
| 04 | `playbooks/04_Configure_Pgpool.yml` | Adds the PGDG repo and installs pgpool-II 4.7 (Debian), writes `pgpool.conf` + **OS-conditional watchdog config** (inline params in `pgpool.conf` on both distros, 4.7), creates the `pgpool_admin` and health-check roles (SQL on psql stdin), `pool_hba.conf` + `pool_passwd` (plaintext for SCRAM, plus `pgpool_app_users`) + `pcp.conf`, sets empty failover/failback/follow_primary commands (Patroni owns failover; pgpool only pools), `auto_failback`, a short `search_primary_node_timeout`, the routing-role sync timer, removes the retired `failover.sh` / `follow_master.sh`, sets `pgpool_node_id`, and starts the watchdog cluster so the VIP is claimed. **Auto-detects VIP interface** (`eth0` on CentOS, `enp3s0` on Debian). |
| 05 | `playbooks/05_Configure_Pgbackrest.yml` | Installs/connects pgBackRest on the backup node, exchanges SSH keys with all PG nodes (using `StrictHostKeyChecking accept-new` for non-interactive automation), writes `pgbackrest.conf` with stanza `pgcluster`, then **runs `stanza-create` and an initial `--type=full backup` automatically** and then the stanza check; the play **fails** (with a `stanza-upgrade` hint) if any of the three fails, for example when a re-bootstrapped database meets the old stanza. |
| 06 | `playbooks/06_Configure_Cluster_Health.yml` | Deploys two systemd timers: `patroni-self-heal.timer` (30s, restarts crashed local Patroni member) and `cluster-health.timer` (60s, checks etcd quorum, Patroni leader, pgpool watchdog quorum, backend status, VIP presence). Logs to `/var/log/patroni/cluster_health.log`, writes Prometheus textfile metrics for PMM's node_exporter, fires `health_alert_command` on CRITICAL. Also deploys durable event log (`leader_events.log`) and monotonic Prometheus counters for every leader election, read-only leader event, and etcd quorum loss. |
| 07 | `playbooks/07_Install_Pmm_Monitoring.yml` | Pulls and runs the PMM Server Docker container on the backup node (cleans stale `pmm-data` volume first), opens the firewall for it, installs PMM Client on all 3 PG nodes (skips `pg_stat_monitor` on Debian where the package doesn't exist), and registers them with the server. Optional: not imported by `site.yml`. |
| Optional | `playbooks/Optional_Configure_Switchover_Signal.yml` | Deploys `pgpool_role_signal.sh` as Patroni's `on_role_change` callback. On promotion to primary, it confirms via `patronictl` that THIS node holds the DCS leader lease, maps the local IP to a pgpool backend node_id, and runs `pcp_promote_node` on ALL pgpool nodes (including the VIP-holding watchdog leader) — eliminating the ~4-minute polling gap observed on clean switchover. **Baked into `playbooks/03_Configure_Patroni.yml` for fresh installs; only needed to retrofit an existing cluster. Not imported by `site.yml`.** |

## Default Values You Should Know

| Setting | Value |
|---------|-------|
| Cluster scope (PostgreSQL name) | `pgcluster` |
| Patroni namespace | `percona_lab` |
| PostgreSQL version | 16 |
| Data directory | `/postgres/data/16/pgcluster` |
| etcd token | `PostgreSQL_HA_Cluster_1` |
| etcd data directory | `/var/lib/etcd` |
| **Floating VIP** | **`192.168.122.200`** on port **9999** |
| VIP network interface | `eth0` (change if your NIC differs) |
| pgBackRest stanza | `pgcluster`, repo at `/postgres/pgbackup` |
| PMM Server URL | `https://192.168.122.153:443` |
| Patroni REST API | `:8008` on every node |
| PCP port / user | `9898` / `pgpool_pcp` |

---

## Further Reading

- [Quick Start](../getting-started/quick-start.md) — run these playbooks
- [Manual Deployment](manual.md) — what each playbook automates, by hand
