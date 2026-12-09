# Production-Focused Audit — `marufmoinuddin/patroni-pgpool-ansible`
**Mandatory reference:** `devopsuzb/postgresql_cluster` (b665c28) · **Audit date:** 2026-12-09 · **Method:** read-only static analysis, documented-behavior reasoning, source-level verification of pgpool-II V4_7_STABLE and pgBackRest/etcd/Patroni documentation. No VMs, no live clusters, no failure injection, no repository modification.

Confidence labels used throughout: **VERIFIED** (from repository contents / upstream source / official docs), **THEORETICAL** (derived from configuration + documented behavior), **UNVERIFIED** (needs runtime testing or missing information). Historical operator lab artifacts under `tests/artifacts/2026-08-12-clean-slate/` are cited as **recorded operator evidence** — they are real, but were not produced or re-verified by this audit.

---

## 1. Executive Verdict

**NO-GO** (as-is, for the stated telco workload).

The repository demonstrates genuinely sound HA reasoning (Patroni as sole promotion authority, watchdog-quorum VIP, self-heal with leader guards, honest lab evidence), but it cannot satisfy the stated hard constraints: acknowledged-commit durability is not configured (async replication only, no `synchronous_mode`), every default entry point (`site.yml`, playbooks 01/03/05) **unconditionally destroys live cluster data, DCS state, and the backup repository on re-run**, and the access layer caps the cluster at **64 concurrent client sessions** with a backend-connection demand (worst case 256/instance) that exceeds the playbook's own PostgreSQL `max_connections` ceiling (≤200). Three pgpool parameters the repo relies on (`master_slave_mode`, `master_slave_sub_mode`, `wd_quorum_exit`) **do not exist in pgpool-II 4.7** — the cluster runs correctly only because `backend_clustering_mode`'s compiled default happens to be `streaming_replication`.

---

## 2. Architecture Overview

### Primary repository (marufmoinuddin/patroni-pgpool-ansible)

Flat playbook layout (no roles, no CI): `01` Percona package install/purge → `02` etcd (3 members, co-located on DB nodes by default, optional `[etcd_nodes]` witness group) → `03` Patroni (pgtune-style parameter math, softdog self-fencing) → `04` Pgpool-II 4.7 with watchdog heartbeat + delegate VIP + failover/follow_master/reattach scripts → `05` pgBackRest (dedicated `pg_backrest` host, SSH transport) → `06` self-heal + cluster-health timers → `07` PMM (disabled by policy). Optional playbook wires the Patroni `on_role_change` callback that signals pgpool on promotion.

```mermaid
flowchart LR
  APP[Applications] -->|VIP .200:9999| VIPD[pgpool watchdog leader\ndelegate_ip 192.168.122.200]
  VIPD --> PGP[pgpool-II 4.7 x3\nnum_init_children=64 max_pool=4\nroot (RHEL) / postgres (Debian)]
  PGP -->|health+sr_check, pcp| PG[(PostgreSQL 16 x3\nPatroni primary/replica/replica)]
  PG <-->|async streaming + slots| PG
  PAT[Patroni x3\nREST :8008 no auth] -->|http :2379 no TLS/auth| ETCD[(etcd x3\n0.0.0.0:2379 plaintext)]
  PG -.->|archive-push SSH| BR[(pgBackRest host .153\nrepo1-retention-full=1)]
  TH[systemd timers\nself-heal 30s / health 60s / reattach 15s] -.-> PAT
  TH -.-> PGP
```

Key structural facts (VERIFIED): Patroni owns promotion; pgpool scripts only reconcile routing (`04:548-628` attach/detach, `06:673-769` reattach, `files/pgpool_role_signal.sh` promote *routing role* after Patroni-leader confirmation). etcd is co-located with PG+Patroni+pgpool on all 3 nodes by default (`02:21-26`), making a single host loss cost one DB member **and** one etcd member, and etcd a shared write-availability dependency (the repo's own README:20 records etcd being identified as a write-availability SPOF in cascading-failure testing).

### Reference repository (devopsuzb/postgresql_cluster)

41-role, CI-tested project (Molecule matrix across ~14 distros, ansible-lint/yamllint/flake8 workflows, `.github/workflows/molecule.yml`). Default topology: Patroni + etcd (dedicated `[etcd_cluster]` group recommended) + HAProxy role-aware routing (`/primary`, `/replica?lag=…`, `/sync`, `/async` health checks against the Patroni REST API, `haproxy.cfg.j2:28-48,67-88,108-129,149-170`) + PgBouncer (`max_client_conn=10000`, `pgbouncer.ini.j2:28`; `vars/main.yml:310`) + vip-manager watching the DCS leader key (`vip-manager.yml.j2:7-9`) or keepalived when HAProxy is load-balanced. pgBackRest **or** WAL-G optional, with scheduled cron backups (`roles/pgbackrest/tasks/cron.yml`, `vars/main.yml:552+`), S3/GCS/Azure repo types (`vars/main.yml:491`), bootstrap-from-backup and PITR documented in README. Versions pinned in `vars/main.yml` (Patroni 3.2.2:15, etcd 3.5.11:67, vip-manager 2.3.0:54, PG 16:147). Supports adoption of an existing PostgreSQL (`postgresql_exists='true'`, README).

```mermaid
flowchart LR
  APP[Applications] --> VIP[cluster_vip]
  VIP --> HA[HAProxy xN\n/primary /replica?lag /sync /async\nmaxconn 10k/listener]
  HA --> PB[PgBouncer x3\nmax_client_conn=10000\ntransaction/session pool]
  PB --> PG[(PostgreSQL + Patroni x3)]
  PAT[Patroni] --> ETCD[(etcd x3 dedicated)]
  VM[vip-manager] -->|watch /service/scope/leader| ETCD
  VM -->|ip addr add/del| VIP
  BR[pgBackRest / WAL-G\nscheduled cron, S3 repo] -.-> PG
```

Reference weaknesses found (for fairness): same insecure-by-default posture in places — etcd plaintext HTTP with no auth (`roles/etcd/templates/etcd.conf.j2`, all `http://` URLs), Patroni REST auth commented out (`patroni.yml.j2:26-30`), `host all all 0.0.0.0/0` bootstrap pg_hba (`patroni.yml.j2:120`), a hardcoded sample PgBouncer auth password in committed vars (`vars/main.yml:322`: `pgbouncer-parol-ojqw489Hf4`), keepalived VRRP `auth_pass 1ce24b6e` committed (`keepalived.conf.j2:28`), and an ansible-lint `skip_list` that suppresses exactly the rules the primary fails most (`.config/ansible-lint.yml`: `ignore-errors`, `no-changed-when`, `risky-file-permissions`, `command-instead-of-shell`). None of these reach the primary's severity.

---

## 3. Comparative Scorecard

| Dimension | Primary | Reference | Justification (evidence) |
|---|---|---|---|
| HA architecture | 6 | 8 | Primary: correct authority split, watchdog-quorum VIP, optional etcd witnesses documented; but co-located etcd = shared SPOF (own README:20), phantom params, Debian-path VIP defect (H4). Reference: dedicated DCS group, DCS-driven vip-manager, pre-checks, existing-cluster adoption. |
| Data durability | 3 | 6 | Primary: async only (no `synchronous_mode`), archive_mode off by default, retention-full=1, repo purged on re-run, no repo2. Reference: sync knobs exist (default off too), scheduled backups, S3 option, PITR docs. |
| Failover safety | 5 | 7 | Primary: `maximum_lag_on_failover=1MB`, pgpool scripts never promote, quorum-gated VIP; but `wd_quorum_exit` fiction, `failover_on_backend_error=on` detach-storm risk, sr_check user lacks `pg_monitor`, unbounded `primary_start_timeout` path. Reference: HAProxy checks REST directly, `on-marked-down shutdown-sessions`, `master_start_timeout` exposed. |
| Connection handling | 2 | 8 | Primary: 64-session hard cap per instance (`04:484`; pgpool 4.7 docs: num_init_children = concurrent client limit), backend demand 256/instance vs PG max_connections ≤200 (formula `03:80-88`). Reference: HAProxy maxconn 100k global/10k per listener + PgBouncer 10k clients with multiplexing and `*_direct` bypass ports. |
| Performance scalability | 3 | 7 | Primary: `log_per_node_statement=on` (`04:503`), no basebackup `max-rate`, no sysctl/io-scheduler/THP tuning. Reference: pgbouncer multi-process `so_reuseport`, io-scheduler/sysctl/THP/swap roles. |
| Security | 2 | 4 | Primary: etcd 0.0.0.0 plaintext unauth (`02:167`), REST 0.0.0.0 no auth (`03:350-352`), pgpool as root w/ DAC_OVERRIDE (`04:879-885`), world-readable secrets (`03:342`; `04:194-207,268-277,332-337`), watchdog 0666 (`03:313-317`), no firewall, `disable_gpg_check` ×13. Reference: also insecure-by-default but ships a firewall role, etcd auth/TLS knobs, non-root chrooted haproxy. |
| Backup and recovery | 3 | 7 | Primary: one-shot initial backup with `ignore_errors` + manual instructions (`05:605-627`), retention-full=1, single local repo purged on re-run (`05:67-74`), only `pgbackrest check` evidence. Reference: cron full+diff schedules, multi-cloud repo types, PITR/bootstrap docs. |
| Automation quality | 3 | 8 | Primary: flat playbooks, no CI/tests-of-record for automation, 336 ansible-lint findings incl. 32 `ignore-errors`, destructive re-runs, self-admitted "rebuilds the world" (`docs/operations/production-recommendations.md:15`). Reference: 41 roles, Molecule matrix, upgrade/scale playbooks; minus lint skip_list gaming. |
| Observability | 5 | 5 | Primary: genuinely good 60s health monitor (etcd quorum, leader writability, watchdog, VIP, prom textfile, alert hook) + self-heal; but no lag/WAL/disk/backup/conn-saturation alerts, PMM disabled. Reference: netdata role + haproxy stats; no telco-grade alerting shipped either. |
| Production readiness | 2 | 7 | Primary: destructive re-run + capacity ceiling + security holes disqualify telco production as-is. Reference: community-hardened, CI-tested, operationally documented (scaling, upgrade, DR). |

---

## 4. Findings Table (sorted by severity)

| ID | Sev | Repository | File:Line | Evidence | Impact | Recommended Fix |
|---|---|---|---|---|---|---|
| C1 | CRITICAL | primary | `01_Install_Percona.yml:46-196` | Play "Purge existing Patroni and PostgreSQL installations" runs on `hosts: all` with no guard: stops services, purges packages, removes `/var/lib/pgsql/{{pg_version}}` (166-175), `/postgres/data` (154-163), patroni/pgpool/pgbackrest dirs (144-196) | Any run of `site.yml` (which imports 01, `site.yml:5`) wipes a live cluster's data and configs; repeated-deployment safety = 0 | Guard all purge/wipe tasks behind an explicit `fresh_install: true` flag (like 02's `etcd_force_reset`), or split bootstrap vs. config playbooks |
| C2 | CRITICAL | primary | `03_Configure_Patroni.yml:156-237` | Unconditional: stop Patroni+PG (156-164), `pg_dropcluster`/`rm data_dir` (166-178), remove `data_dir`, `base_data_dir`, `/postgres/pgbackup/*` (199-213), `rm -rf {{data_dir}}` (220-222), etcd key deletion loop (225-237) | Re-running 03 destroys the running cluster; repo's own `Optional_Configure_Switchover_Signal.yml:8-9` admits "03 ... wipes data + etcd keys" | Same guard approach; make 03 idempotent (config-render + restart-if-changed) |
| C3 | CRITICAL | primary | `03:225-237,248` + `03:346` + docs | Cleanup deletes `/percona_lab/maruf*` (dcs_namespace prefix) — but `dcs_namespace` is **not a Patroni parameter** (Patroni docs: `namespace`, default `/service`); keys actually live under `/service/maruf/*`. Docs repeat the wrong path (`production-recommendations.md:16`) | DCS cleanup is a no-op: on re-run, `initialize`/`members/*` keys persist while data dirs are wiped → Patroni tries to join a phantom cluster → **wedged cluster**, recovery needs manual wipe at the *correct* path (undocumented) | Render `namespace: {{ dcs_namespace }}` (real key), or drop manual key deletion in favor of 02's `etcd_force_reset`; fix docs |
| C4 | CRITICAL | primary | `05_Configure_Pgbackrest.yml:61-74,275-289` | Purge `percona-pgbackrest` + `file: absent` on `/postgres/pgbackup` (the **backup repository**) and `/etc/pgbackrest.conf` — unconditional, on both the repo host and all pg nodes | Re-running 05 destroys **all backups** and backup config on a production cluster; combined with C1/C2 a full site.yml re-run leaves no cluster and no backups | Never delete the repo in automation; separate install vs. config; retention changes only |
| C5 | CRITICAL | primary | `03:370-396` (bootstrap dcs) | No `synchronous_mode`/`synchronous_mode_strict` anywhere (grep: absent); async replication with `maximum_lag_on_failover: 1048576` (375) | Target constraint "no loss of acknowledged committed transactions" **not met by configuration**: a failover can discard up to ~1MB of acknowledged commits (bounded, not zero). Patroni docs: synchronous_mode "makes sure that successfully committed transactions will not be lost at failover" | Enable `synchronous_mode: true` (+ evaluate `synchronous_mode_strict`), accept the documented write-availability tradeoff; expose as variables |
| H1 | HIGH | primary | `02:160-170` (+ `variables.yaml.example:133`) | etcd unit: `--listen-client-urls http://0.0.0.0:2379`, all peer/advertise URLs `http://`, no TLS, no auth flags | etcd docs: unsecured etcd "can expose its data to any clients" — anyone on the segment can read/rewrite the cluster brain (leader, members, config), i.e., destroy or hijack the cluster via `etcdctl put/del` | etcd TLS (peer+client) + client cert auth or RBAC; bind client URLs to node IPs; at minimum a firewall (see M7) |
| H2 | HIGH | primary | `03:350-352` | `restapi: listen: 0.0.0.0:8008`, no `authentication:`, no TLS | Patroni REST API control endpoints documented: `POST /switchover`, `POST /failover` ("can cause data loss" per docs), `PATCH /config` — network-reachable unauthenticated | `restapi.authentication` (username/password) + `certfile/keyfile`; bind to node IP |
| H3 | HIGH | primary | `04:387-388,440,464,836` (+ `variables.yaml.example:101-104`) + `04:811-853` | `master_slave_mode`/`master_slave_sub_mode`: zero hits in pgpool-II V4_7_STABLE `src/` and 4.7.3 docs; removed in 4.2 ("Unify … into backend_clustering_mode", `doc/src/sgml/release-4.2.sgml`). `wd_quorum_exit`: zero hits in source, docs, and `src/sample/pgpool.conf.sample`. `pgpool_watchdog.conf`: zero hits in source/docs | All are unknown parameters → ignored-with-log ("Invalid parameter settings … are ignored (but logged)", pgpool docs 5.1.2). The cluster runs streaming **because the compiled default `backend_clustering_mode = CM_STREAMING_REPLICATION`** (`src/config/pool_config_variables.c:2392`) — correct by accident. The "pgpool exits on quorum loss" guarantee does not exist (VIP is still quorum-gated via documented `delegate_ip` behavior, but operators' mental model is wrong) | Set `backend_clustering_mode = streaming_replication` explicitly; delete `wd_quorum_exit` and `pgpool_watchdog.conf`; fix docs/blog claims |
| H4 | HIGH | primary | `04:879-882` vs `04:474-477,848-851` + `04:899-907` | systemd override sets `User=root` only `{% if RedHat %}`; Debian's packaged `pgpool2.service` runs `User=postgres` (sources.debian.org, 4.7.3-2); `if_up_cmd` = `/usr/sbin/ip addr add …` **without sudo**; the deployed sudoers grant (`postgres ALL=NOPASSWD: /usr/sbin/ip, /usr/sbin/arping`) is never referenced by any command | On Debian/Ubuntu (supported path per README:7, Debian branches everywhere), watchdog VIP escalation fails: postgres cannot run `ip addr add` → **VIP never comes up after failover**. pgpool docs example-cluster prescribes `sudo` inside `if_up_cmd` when non-root | Use the docs' sudo recipe in `if_up_cmd/if_down_cmd/arping_cmd` on Debian (grant already exists), or set `User=root` consistently; set `heartbeat_device` empty when non-root |
| H5 | HIGH | primary | `03:338-344`; `04:194-207,216-230`; `04:332-337` | `patroni.yml` written `mode: '0644'` containing postgres/replicator/admin passwords; `/tmp/pgpool_admin.sql`, `/tmp/pcp_user.sql` created by `copy` with **no mode** (default 0644) containing SUPERUSER passwords and never removed; `pgpool.conf` 0644 with inline `health_check_password`/`sr_check_password` | World-readable superuser credentials on every DB node; any local user (or compromise of an unprivileged service) reads the postgres superuser password | `mode: '0600'` (patroni.yml), `0640` root:postgres for pgpool files; write SQL via stdin to psql with 0600 temp + cleanup |
| H6 | HIGH | primary | `04:879-885`; `03:312-323` | RHEL pgpool runs as **UID 0** with `CapabilityBoundingSet=… CAP_DAC_OVERRIDE`; `/dev/watchdog` udev rule `MODE="0666"` | Network-facing SQL-protocol parser as root: any pgpool bug = root RCE; any local user can feed `/dev/watchdog` (disable Patroni self-fencing) or force reboots | Run pgpool non-root with `AmbientCapabilities=CAP_NET_RAW` (heartbeat fallback works without root — `src/watchdog/wd_heartbeat.c:219-222` only logs), watchdog device `0660 postgres` via udev OWNER |
| H7 | HIGH | primary | `04:484-491` vs `03:80-88` | `num_init_children = 64`, `max_pool = 4`; pgpool docs: num_init_children is the concurrent client limit (excess clients **block**, not reject); backend connections "may reach num_init_children * max_pool" = 256/instance; Patroni caps `max_connections = min(200, max(100, cpu*50))` = 150 (3 vCPU) to 200 | Design ceiling **64 client sessions** through the VIP holder vs. requirement "extremely high concurrent connection counts"; worst-case backend demand 256 > max_connections 150-200 → "sorry, too many clients already" on the primary under load | Redesign access layer (see §9: HAProxy+PgBouncer+vip-manager) or coherently re-size: `max_connections ≥ num_init_children×max_pool + health/sr/PCP headroom`, raise `num_init_children`, add `reserved_connections` |
| H8 | HIGH | primary | `03:398-404` + `05:451-457` + `06` (absent) | `use_slots: true` with **no `max_slot_wal_keep_size`**; after 05, `archive_mode=on` with archive_command = SSH push to a single repo host, `ignore_errors` on the `patronictl edit-config`/restart; no WAL/disk alerting anywhere in 06 | A crashed replica's slot retains WAL unboundedly; a down/slow repo host stalls archiving → `pg_wal` grows until PANIC halts the cluster; **no alert fires** (06 checks etcd/leader/watchdog/VIP only) | Set `max_slot_wal_keep_size` (e.g., 100-200GB), alert on `pg_wal` size/slot lag/disk%, add archive-failure fallback spool |
| H9 | HIGH | primary | `04:239-260,411-412` | `sr_check_user = pgpool`, created without `pg_monitor` and without superuser; pgpool 4.7 docs: sr_check user "must be a PostgreSQL super user or in `pg_monitor` group" | Documented privilege violation → `pg_stat_replication` unreadable by sr_check → `delay_threshold = 10000000` (10MB) lag gate likely unmeasurable → **reads routed to lagging replicas** (stale reads) despite the threshold | `GRANT pg_monitor TO pgpool;` in 04's user-creation block |
| H10 | HIGH | primary | `05:605-627,167` | `stanza-create` + initial full backup run **once** with `ignore_errors: yes` and "run it manually" debug messages; `repo1-retention-full=1`; single local repo (no repo2/S3); no restore procedure or restore drill anywhere in docs/artifacts | No scheduled backups exist in automation; a corrupted sole full backup = no usable restore point; backup age/health unmonitored | Cron/systemd-timer full+diff schedule, `repo1-retention-full ≥ 3`, add S3/object repo, `pgbackrest check` on a timer + quarterly restore rehearsal (reference: `vars/main.yml:552+`, `roles/pgbackrest/tasks/cron.yml`) |
| M1 | MEDIUM | primary | `variables.yaml.example:97-99`; `04:438,462,834` | `watchdog_authkey: ""` default; pgpool docs: empty "disables the watchdog authentication", and auth "is also applied to the heartbeat signals" | Unauthenticated watchdog/heartbeat UDP packets: an on-segment attacker can spoof peer heartbeats / watchdog IPC | Generate a strong shared `wd_authkey` in variables.yaml and render it |
| M2 | MEDIUM | primary | `05:435-462` | `patronictl edit-config … --force` and `patronictl restart {{scope}} --force` both `ignore_errors: yes`; cluster-wide restart to apply `archive_mode` | Archive enablement can silently fail (no archiving, no error) or restart every member mid-deploy | Assert success; restart only affected members; verify `archive_mode` in `SHOW` afterwards |
| M3 | MEDIUM | primary | `04:516` | `failover_on_backend_error = on`; pgpool docs: with it on, backend connection errors trigger failover (detach + `failover_command`) | Transient single-session errors can escalate to node-detach + a 50s reconciliation script run; with Patroni already owning failover this is noise + availability risk | Set `failover_on_backend_error = off` (Patroni is the failure authority; pgpool should reconcile routing only) |
| M4 | MEDIUM | primary | `04:586-601` | `failover.sh` polls up to 10×5s inside pgpool's failover path before `pcp_attach_node` | pgpool stops accepting new client sessions while failover_command runs (documented); adds up to 50s to the client-visible failover window | Reduce poll (2-3×2s), rely on the `on_role_change` callback + reattach timer for the tail |
| M5 | MEDIUM | primary | `03:371-374` | `primary_start_timeout` not set → Patroni default 300s; docs worst-case failover formula `loop_wait + primary_start_timeout + loop_wait` | PG process crash with host alive = up to **~320s** write unavailability before failover (host-loss path is ~30-40s) | Set `primary_start_timeout: 30-60` for telco fast-failover expectations |
| M6 | MEDIUM | primary | `04:371,522`; `03:442-443` | `ssl = off` in pgpool (frontend); no `backend_ssl*` settings; pg_hba has no `hostssl` lines | Cleartext on every hop: app→pgpool, pgpool→PG, replication — credentials and CDR/traffic data on the wire | TLS end-to-end (pgpool `ssl*`, `backend_ssl*` per backend, `hostssl` in pg_hba) |
| M7 | MEDIUM | primary | whole repo (absent) + `03:464`; `04:323,347,350` | No firewall role/rules anywhere (only PMM 443 ACCEPT in `07:37-52`); PG listens 0.0.0.0:5432, pgpool/PCP `'*'`, REST 0.0.0.0:8008, etcd 0.0.0.0:2379 | Control-plane ports reachable from any network the host can see; security rests entirely on passwords that don't exist for etcd/REST | Ship a firewall role/variables (reference vendors `ansible-role-firewall`) restricting 5432/2379/2380/8008/9898/9000/9694 to the cluster subnet |
| M8 | MEDIUM | primary | `01:131,141,227,257,284,307,330,339,345,354,365,373,395` | `disable_gpg_check: true` on Percona/EPEL/pgpool dnf installs | No GPG verification of DB-engine packages; repo/signing compromise installs arbitrary code on all DB nodes | Remove `disable_gpg_check` (Percona ships signed metadata); pin versions |
| M9 | MEDIUM | primary | `04:197-228` | `pgpool_admin` and `pcp_user` created as **SUPERUSER LOGIN** roles; PCP auth doesn't need a PG login at all | Two gratuitous superuser accounts with network-reachable logins widen the attack surface | `pgpool_admin`: no superuser; `pcp_user`: no PG login needed (PCP auth is `pcp.conf` md5) |
| M10 | MEDIUM | primary | `04:498-505`; `03:410-411`; `04:572,702` | "Production tuned" logging: `log_per_node_statement = on`, `log_min_messages = info`, `log_connections = on` (pgpool + PG); failover/reattach logs append forever, no rotation | Every SQL statement logged per node → I/O contention + log growth under telco load; journal/log dirs fill | `log_per_node_statement=off`, `log_min_messages=warning`, logrotate for `/var/log/pgpool{,2}` |
| M11 | MEDIUM | primary | `03:478-481` | `create_replica_methods: [basebackup]` with `checkpoint: 'fast'`, no `max-rate` | Replica re-clone saturates primary I/O/network during business hours (reference bounds `basebackup: max-rate: '100M'`, `patroni.yml.j2:204`) | Add `max-rate: '100M'` (or use pgbackrest restore method) |
| M12 | MEDIUM | primary | 32 tasks (ansible-lint `ignore-errors` count) incl. `04:209-260` user creation, `02:210-235` etcd verify, `05:605-615` | `ignore_errors` on user creation, etcd health checks, stanza creation | Deploy "succeeds" with broken auth/etcd/backups; failures invisible in PLAY RECAP | Convert to assertions (`failed_when`/`register`+`assert`); reserve ignore_errors for genuine best-effort cleanup |
| M13 | MEDIUM | primary | `04:441-446,465-470,838-843` | Debian branch sets `heartbeat_deviceX = '{{ vip_interface }}'` while pgpool runs as postgres; docs: device "only applicable if … started with root privilege"; source: non-root logs "requires root privilege" and falls back to routing (`wd_heartbeat.c:219-222`) | Functional but misdocumented; hides the actual (root-dependent) design on RHEL | Set `heartbeat_device` empty on non-root deployments (docs: "If not, leave it as an empty string") |
| M14 | MEDIUM | primary | `02:210-235` | etcd `member list` / `endpoint health` verification tasks are `ignore_errors: true` with no assertion | A 2-member or dead etcd passes the playbook; Patroni problems surface later | Assert `endpoint health` success on all endpoints before proceeding |
| M15 | MEDIUM | primary | `03:371-374` | `ttl: 30, loop_wait: 10, retry_timeout: 10` — satisfies documented rule `loop_wait + 2*retry_timeout <= ttl` **exactly at the boundary** (30 ≤ 30) | Valid but zero margin: GC/IO pauses near 30s risk leader-key expiry flapping; repo's own docs advise "comfortably above loop_wait" | e.g. `ttl 30, loop_wait 5-6, retry_timeout 5-6` (15-18 ≤ 30) after lab re-validation |
| M16 | MEDIUM | primary | git `dfadac4` + `docs/operations/production-recommendations.md:16` + README:13,20 | Commit message contains a pasted AI-assistant prompt (leaks internal instructions); docs/blog repeat phantom claims (`pgpool_watchdog.conf`, `wd_quorum_exit`) and the wrong etcd key path `/percona_lab/maruf/*` | Misleads future operators; the wrong key path can send a real incident response down a dead end | Rewrite docs claims per H3/C3; conventional commit messages |
| L1 | LOW | primary | `files/pgpool_role_signal.sh:103` (with `set -u` at :35) | `$MY_IP` never defined (defined: `MY_HOST`:69, `MY_IPS`:90); shellcheck SC2153 confirms "MY_IP may not be assigned. Did you mean MY_IPS?" | Error path dies with "unbound variable" instead of the intended log line; callback exits non-zero (Patroni logs a warning, promotion unaffected) | Use `$MY_HOST`/`$MY_IPS`; template `PCP_PORT`/`PCP_USER` from variables (currently hardcoded :46-47, drifts if overridden) |
| L2 | LOW | primary | `04:794` | Reattach timer runs every **15 seconds** (`OnUnitActiveSec=15`) | 3 nodes × (patronictl + 3×pcp_node_info + occasional pcp) every 15s — harmless but noisy; state-file stability guard makes 15s defensible, 30-60s suffices | Raise interval; keep the 2-run stability guard |
| L3 | LOW | primary | `04:320` + `03:275` | `pool_hba`: `local all all trust`; pgpool socket in `/var/run/postgresql` (0755 on RHEL; Debian default dir is group-writable) | Local shell users in the socket group connect without passwords through pgpool | `local … peer/scram` or restrict socket dir perms |
| L4 | LOW | primary | `03:468` + `docs/operations/security.md:23` | `pgpass: /tmp/pgpass0` (acknowledged in docs) | Superuser/rewind credentials in /tmp (Patroni-created, but world-readable location by convention) | `pgpass: /var/lib/pgsql/.pgpass_patroni` (reference pattern, `patroni.yml.j2:136`) |
| L5 | LOW | primary | `04:155,670-672` | "CREATE PGROOL USERS" typo; comment claims pcp status digit "2=up, 3=down" (docs: 1 and 2 are both up-states) | Cosmetic; scripts use the status *name* field ($5), so behavior is correct | Fix comments |
| L6 | LOW | reference | `vars/main.yml:322`; `keepalived.conf.j2:28`; `.config/ansible-lint.yml` | Hardcoded sample PgBouncer auth password; VRRP `auth_pass`; lint skip_list suppresses ignore-errors/no-changed-when/risky-file-permissions | Operators may ship sample creds; CI badge overstates rule coverage | Force-change secrets at deploy; tighten skip_list over time |
| L7 | LOW | primary | `README.md:7` | "production-grade" claim vs. C1-C5/H1-H10 | Expectation mismatch for adopters | Reword after P0/P1 fixes |

**PASS notes (verified strengths worth keeping):** Patroni sole promotion authority across all pgpool scripts (checklist 23: PASS); `data-checksums` at initdb (`03:437`) + `wal_log_hints: on` (pg_rewind-safe); softdog self-fencing configured (`03:359-368`); `etcd_force_reset` guard + persistence/tmpfs guards in 02/03; `patroni --validate-config` gate (`03:503`); `wait_for_etcd.sh` ExecStartPre (`03:510-543`); watchdog `wd_priority` deterministic VIP leadership (`04:437,461,833`); reattach script's Patroni-leader-confirmed, two-run-stable role correction (`04:741-762`); self-heal refuses to restart the leader (`06:75-78`); health monitor's "DCS leader but read-only" false-positive detection (`06:209-231`); pgBackRest `backup-standby=y` + bounded SSH/protocol timeouts (`05:175,177,375` + `05:518-529`); honest failure-testing artifacts; `pcp_node_info` awk field positions **correct** per 4.7 docs ($5 status name, $6 backend status, $7 role, $8 backend role — `04:728-732`, `06:296`, docs pcp-node-info field list).

---

## 5. Technical Checklist (A.1–E.57)

**A. Consensus and failover**

| # | Item | Verdict | Evidence |
|---|---|---|---|
| 1 | etcd 3-member cluster, persistent storage | **PASS** | `02:21-26` (3 co-located or witness group), `--data-dir={{etcd_data_dir}}` (`02:162`), tmpfs refusal guard (`02:55-60`) |
| 2 | etcd isolated from PG data storage | **FAIL** | Same host/disk by default (`etcd_data_dir: /var/lib/etcd`, `variables.yaml.example:132`); only advisory "separate disks" in `production-recommendations.md:7` |
| 3 | etcd TLS + auth | **FAIL** | All URLs `http://`, no cert/auth flags (`02:160-170`); Patroni etcd3 has no protocol/cacert/username (`03:354-357`) |
| 4 | ttl/loop_wait/retry_timeout valid | **PASS** | 30/10/10 satisfies documented rule `loop_wait + 2*retry_timeout <= ttl` (exactly at boundary — see M15) |
| 5 | `loop_wait + 2*retry_timeout <= ttl` | **PASS** | 10+2×10 = 30 ≤ 30 (Patroni dynamic_configuration docs) |
| 6 | Theoretical failover detection/recovery time | **THEORETICAL** | Host loss: leader-key expiry ≤ ttl 30s + election ≤ loop_wait 10s ≈ **30-40s** worst; PG-process crash: up to `loop_wait+primary_start_timeout+loop_wait` ≈ **320s** (M5). Recorded operator evidence: <15s host-loss (artifacts) |
| 7 | Watchdog/fencing configured | **PASS (partial)** | Patroni softdog `mode: automatic` (`03:359-368`); pgpool watchdog quorum-gated VIP (`delegate_ip` docs behavior). pgpool-side "exit on quorum loss" claim is phantom (H3) |
| 8 | Watchdog permissions safe | **FAIL** | `/dev/watchdog` udev `MODE="0666"` (`03:313-317`) — world-writable fencing device |
| 9 | Synchronous replication enabled appropriately | **FAIL** | Absent entirely (C5) |
| 10 | Consequences of sync mode / maximum_lag_on_failover | **THEORETICAL** | Async: failover can drop ≤1MB acknowledged WAL (`03:375`); sync mode would trade write availability during replica loss (documented Patroni behavior) |
| 11 | Can acknowledged commits be lost? | **FAIL (config)** | Yes, under the shipped async configuration (C5); recorded lab evidence showed 0 lost commits *under tested conditions* only |
| 12 | Patroni REST API TLS+auth | **FAIL** | `0.0.0.0:8008`, no auth (`03:350-352`; H2) |
| 13 | Network partition → split-brain? | **PASS (THEORETICAL)** | Partitioned primary loses etcd quorum → softdog self-fence (`03:359-368`); VIP quorum-gated per docs; stale-VIP-after-kill-9 residue recorded in operator artifacts (manual `ip addr del` needed) |
| 14 | Cluster recovery when one etcd member fails | **PASS (THEORETICAL)** | 2/3 quorum survives; Patroni has all 3 endpoints (`03:43-45`); etcd Restart=always (`02:172`); rejoin via `initial-cluster-state existing` derivation (`02:90-97`) |
| 15 | Quorum-failure scenario preventing safe failover | **FAIL (design)** | 2 simultaneous host losses (of 3 co-located) = no etcd quorum → no leader election → total write outage until a member returns; witness-group option exists but is opt-in (`hosts.ini.example:9-22`) |

**B. Connection pooling and routing**

| # | Item | Verdict | Evidence |
|---|---|---|---|
| 16 | Pooling architecture | **VERIFIED** | pgpool-II 4.7 on all 3 DB nodes, watchdog VIP; single component does routing+pooling+VIP |
| 17 | pgpool params | **VERIFIED** | `num_init_children=64` (`04:484`), `max_pool=4` (`04:486`), `child_life_time=3600` (`04:488`), `client_idle_limit=300` (`04:491`), `load_balance_mode=on` (`04:376`), `delay_threshold=10000000` (`04:414`); `max_connections`(pgpool's own)/`reserved_connections` unset → defaults |
| 18 | Max client sessions per pgpool | **THEORETICAL** | **64 concurrent** (num_init_children, documented limit; excess blocked) + ~128 queued (`listen_backlog_multiplier` default 2) |
| 19 | Backend connection demand | **THEORETICAL** | Worst case 64×4 = **256 per pgpool instance** (documented max_pool multiplication); 768 if apps bypass the VIP and hit all three |
| 20 | PG `max_connections` sufficient? | **FAIL** | 150 (3 vCPU) to 200 (capped) from `03:80-88` < 256 worst-case demand → primary exhaustion under load (H7) |
| 21 | Only VIP holder serves traffic? | **PASS (THEORETICAL)** | Watchdog leader holds `delegate_ip`; standbys don't (documented quorum gating); apps **can** still reach node IPs directly (no enforcement) |
| 22 | Routing-layer SPOF | **PASS/FAIL** | VIP holder not a SPOF (watchdog re-elects, wd_priority tie-break `04:437`); the **pgpool process on the VIP node** is a restart-blast (all pooled sessions die); Debian-path VIP broken (H4) |
| 23 | Failover scripts consistent with Patroni sole promotion authority | **PASS** | `failover.sh` only waits+attaches (`04:548-628`); `follow_master.sh` logs only; `reattach_nodes.sh` Case 2 requires Patroni-leader confirmation + 2-run stability before `pcp_promote_node` (routing role only); `pgpool_role_signal.sh` checks Patroni leader before promoting routing role |
| 24 | Can pgpool and Patroni independently promote PG? | **PASS** | No pgpool path calls `pg_ctl promote`/`trigger`; `pcp_promote_node` changes routing only (documented PCP semantics) |
| 25 | Parameter names vs pinned 4.7 | **FAIL** | `master_slave_mode`/`master_slave_sub_mode` removed in 4.2, absent from 4.7 source/docs; `wd_quorum_exit` absent from source/docs/sample; `delegate_ip`/`delegate_IP` both acceptable (parameter names case-insensitive, docs 5.1.1); `backend_clustering_mode` never set (H3) |
| 26 | Load balancing to lagging replicas | **FAIL (THEORETICAL)** | `delay_threshold=10MB` (generous) and sr_check user lacks `pg_monitor` → lag gate likely unevaluable (H9) |
| 27 | Read-after-write consistency | **FAIL** | No session/statement-level consistency mechanism; 10MB lag tolerance; no app guidance for `primary`-port reads |
| 28 | `pcp_node_info` parsing vs docs | **PASS** | awk $5/$6/$7/$8 = status name / actual backend status / backend role / actual backend role — matches the documented 12-field order (pgpool 4.7.3 pcp-node-info) |
| 29 | `pgpool_role_signal.sh` unbound vars under `set -u` | **FAIL** | `$MY_IP` undefined at :103 (shellcheck SC2153); error path aborts with "unbound variable" |
| 30 | Every script for unbound vars/unsafe assumptions | **PARTIAL** | shellcheck clean apart from SC2153 (L1) and unused-var notes; jinja-placeholder false positives in embedded scripts; no `pipefail` in pipes (ansible-lint `risky-shell-pipe` ×6) |

**C. Storage, WAL, and backup safety**

| # | Item | Verdict | Evidence |
|---|---|---|---|
| 31 | pgBackRest server unavailable →? | **FAIL (THEORETICAL)** | After 05: archiving stalls (SSH push fails), `pg_wal` grows, no fallback spool, no alert (H8); before 05: `archive_mode: off` (documented reasoning at `03:423-433`) — cluster keeps running but no PITR |
| 32 | Failed archiving → unlimited WAL? | **FAIL (THEORETICAL)** | Yes with `archive_mode=on` and unreachable repo; archiver retries forever; nothing caps `pg_wal` |
| 33 | WAL disk-exhaustion alerts/safeguards | **FAIL** | No WAL/disk alerting in `06`; no `max_slot_wal_keep_size`; no archive fallback |
| 34 | Inactive slots → unlimited WAL retention | **FAIL** | `use_slots: true` (`03:379`) without `max_slot_wal_keep_size` (`03:398-404`) |
| 35 | `max_slot_wal_keep_size` | **FAIL** | Not configured anywhere |
| 36 | Backup retention policy | **FAIL (weak)** | `repo1-retention-full=1` only (`05:167`) |
| 37 | Backup verification | **PARTIAL** | `pgbackrest check` run recorded in artifacts (07_pgbackrest_verification.md: 3.1s OK, WAL arrival verified); not automated/scheduled |
| 38 | PITR supported | **PASS (config)** | archive-push + `restore_command` via Patroni `recovery_conf` (`05:451-457`); base backup exists (recorded) |
| 39 | Restore procedures documented | **FAIL** | No restore/PITR runbook in docs/; only stanza-check notes |
| 40 | Evidence of restore testing | **FAIL** | None (no restore drill in artifacts or docs) |
| 41 | Survives loss of one DB node | **PASS** | Patroni failover + pgpool reattach + recorded power-loss artifacts; replica rebuild is manual `patronictl reinit` (documented in 06 header) |
| 42 | Backup repo protected from SPOF | **FAIL** | Single local repo (`repo1-path`), no repo2/S3; plus purged by re-run (C4) |

**D. Security**

| # | Item | Verdict | Evidence |
|---|---|---|---|
| 43 | TLS app→pooler / pooler→PG / replication / Patroni↔etcd / REST clients | **FAIL ×5** | `ssl=off` (`04:371,522`); no `backend_ssl*`; pg_hba no `hostssl`; etcd3 no protocol/certs (`03:354-357`); REST no TLS (`03:350`) |
| 44 | Plaintext paths | **VERIFIED** | All of them: client→pgpool, pgpool→PG, replication, Patroni→etcd (http endpoints, `variables.yaml.example:133`), REST 8008, PCP 9898, watchdog 9000/9694 (authkey empty default) |
| 45 | pg_hba review | **FAIL** | `host all all 0.0.0.0/0 scram` + `::0/0` (`03:442-443`); `local replication … trust` (127.0.0.1, `03:440`); pool_hba 0.0.0.0/0 + local trust (`04:320-323`); no superuser restriction |
| 46 | pgpool/PCP credentials | **PARTIAL/FAIL** | `pool_passwd` plaintext incl. **postgres superuser password** (`04:268-277`, 0640 — plaintext required by SCRAM but superuser inclusion is unnecessary); `pcp.conf` md5 (fine, per docs); `.pcppass` 0600 (PASS per docs requirement); but PCP user is a PG superuser (M9) |
| 47 | Plaintext secrets inventory | **FAIL** | patroni.yml 0644 w/ superuser password (`03:342`); /tmp SQL files default 0644 w/ superuser passwords (`04:194-230`); pgpool.conf 0644 w/ health/sr_check passwords (`04:332-337,393-394,411-412`); pool_passwd plaintext (inherent to pgpool+SCRAM); Ansible vars properly vault-workflowed (`variables.yaml.example:1-12`, .gitignore) ✓ |
| 48 | sudoers | **PARTIAL** | `postgres ALL=(ALL) NOPASSWD: /usr/sbin/ip, /usr/sbin/arping` (`04:899-905`) — any arguments to `ip` (network DoS possible if postgres compromised); task `ignore_errors` so validation failure passes silently; grant unused on RHEL (root) and unused by config on Debian (H4) |
| 49 | Firewall rules | **FAIL** | Absent repo-wide (see M7) |
| 50 | Service users/filesystem permissions | **FAIL** | pgpool as root w/ DAC_OVERRIDE (H6); watchdog 0666 (H8 item 8); data dir 0700 ✓ (`03:272`) |
| 51 | Port exposure | **FAIL** | 5432/2379/2380/8008/9898/9000/9694 + pgpool 9999 all bound to wildcard (`03:464`, `02:167`, `04:347,350`) with no firewall |

**E. Monitoring and operations**

| # | Item | Verdict | Evidence |
|---|---|---|---|
| 52 | Monitoring/alerting integrations | **PARTIAL** | 06 health script + Prometheus textfile + `health_alert_command` hook (`06:136-347`); PMM playbook exists but disabled by policy (`site.yml:10-14`) |
| 53 | Logging and log rotation | **FAIL** | PG logging_collector w/o rotation config; pgpool stderr→journal; `failover.log`/`reattach.log` append forever; no logrotate anywhere |
| 54 | Automated recovery/self-healing | **PASS (partial)** | Self-heal restarts local crashed members, never the leader (`06:39-96`); reattach timer fixes pgpool backend status; **no auto-reinit of crashed replicas** (manual by documented policy) |
| 55 | Can automation act on the wrong node? | **PASS (design)** | Self-heal only ever restarts the LOCAL unit (`06:72-84`); reattach role-correction gated by Patroni leader + stability (`04:741-762`); role-signal checks `hostname -s` vs leader member (`pgpool_role_signal.sh:79-82`) |
| 56 | Alerts: lag/WAL/disk/etcd quorum/leader/PG avail/conn saturation/backup fail/slot growth | **FAIL (6 of 9)** | PASS: etcd quorum, leader present+writable, Patroni/pgpool availability (via wd quorum/backends), VIP (`06:185-311`). FAIL: replication lag, WAL accumulation, disk utilization, connection saturation, backup failure/slot growth — none monitored |
| 57 | Ops runbooks (10 scenarios) | **PARTIAL** | Documented: primary failure (README/troubleshooting), replica failure + reinit (06 header), etcd member loss (`hosts.ini.example:9-22` + 02 header), switchover (`Optional` + docs). Absent: simultaneous primary+VIP failure, network partition runbook (test report exists but no procedure), slow/full disk, sustained high load during failover, disaster recovery/restore |

---

## 6. Repository Comparison Matrix

| Area | Primary (marufmoinuddin) | Reference (devopsuzb) | Better | Explanation |
|---|---|---|---|---|
| Architecture | Flat 8-playbook bootstrap, everything co-located, deploy-once | 41 roles, dedicated DCS/balancer groups recommended, add-node/upgrade playbooks | **Reference** | Operational model survives day-2 ops; primary is a rebuild-the-world installer (its own `production-recommendations.md:15`) |
| PostgreSQL HA | Patroni 4.1.3 (recorded), softdog fencing, async | Patroni 3.2.2 pinned, watchdog optional off/automatic/required | **Tie** | Primary actually enables fencing; reference leaves it configurable but default-off (`vars/main.yml` watchdog mode) |
| Patroni configuration | Hardcoded 30/10/10, no sync knobs, `dcs_namespace` phantom key, pgpass /tmp | Same defaults but `synchronous_mode*`, `master_start_timeout`, `remove_data_directory_on_*`, real `namespace` key, home-dir pgpass | **Reference** | Reference exposes the telco-relevant durability/availability knobs; primary omits them |
| etcd quorum | 3 co-located (witness group optional), http 0.0.0.0, no auth | 3-5-7 dedicated recommended, http node-IP+localhost, auth/TLS knobs exist | **Reference** | Both plaintext by default; reference isolates DCS from DB host loss and binds narrower |
| Failover behavior | Patroni authority + pgpool reconcile scripts + callback; `primary_start_timeout` untuned | HAProxy REST-health routing, `shutdown-sessions`, `master_start_timeout` var | **Reference** | Reference's failure surface has fewer custom moving parts |
| Fencing/watchdog | Patroni softdog **on** (good); pgpool watchdog heartbeat; device 0666 (bad) | Patroni watchdog configurable; no pgpool; vip-manager (no second quorum system) | **Primary (concept) / Reference (implementation)** | Primary's self-fencing is the right telco instinct; its permissions and phantom quorum-exit undermine it; reference avoids the second brain entirely |
| Connection pooling | pgpool 64/4 → 64 sessions, blocked queue, session-per-child | PgBouncer 10k clients, transaction/session modes, reserve pools, `so_reuseport`, auth_query | **Reference** | Two orders of magnitude more concurrent sessions; true multiplexing |
| Load balancing | pgpool statement-level LB w/ delay gate (broken by pg_monitor gap) | HAProxy L4 round-robin per role-port, lag-aware REST checks | **Reference** | Deterministic port semantics (`5000/5001/5002/5003`) beat statement parsing for predictable routing |
| Read/write routing | Implicit (pgpool parses statements) + `black_function_list` | Explicit ports incl. `/sync` and `/async` classes | **Reference** | Telco apps need explicit, auditable routing contracts |
| Replication durability | Async, checksums+rewind on, 1MB failover cap | Async default, knobs for sync mode/quorum, rewind default off | **Primary slightly** (shipped state) | Primary ships pg_rewind+checksums active; reference defaults `use_pg_rewind: false` — but only reference *can* turn sync on via config |
| Backup and PITR | pgBackRest SSH, backup-standby, retention 1, one-shot, repo purge bug | pgBackRest/WAL-G, cron full+diff, S3/GCS/Azure, PITR docs, bootstrap-from-repo | **Reference** | Scheduling, retention, off-site options, and tested bootstrap path |
| TLS and authentication | None anywhere, REST/etcd open, secrets 0644 | None by default, but knobs + non-root haproxy + firewall role | **Reference (both weak)** | Neither is secure-by-default; reference at least has the machinery |
| Ansible idempotency | Bootstrap-only; 01/03/05 destructive on re-run; 02/06/Optional safe | Re-runnable, existing-cluster adoption, pre-checks | **Reference** | Decisive difference for production |
| Security hardening | pgpool root, watchdog 0666, no firewall, GPG checks disabled | Firewall role, sudo/sysctl roles, non-root services | **Reference** | Primary needs the P0/P1 security pass before any staging |
| Monitoring and alerting | 06 health monitor (quorum/writability/VIP) + textfile metrics | netdata role + haproxy stats + confd optional | **Primary (custom checks) / Tie overall** | Primary's leader-writability false-positive detection is genuinely ahead; neither ships telco-grade alert coverage |
| Recovery and rejoin | pg_rewind + manual reinit policy; reattach timer; kill-9 VIP residue recorded | `remove_data_directory_on_rewind_failure/diverged_timelines` knobs, auto-restart policies | **Reference** | Automatic rejoin paths configurable |
| Operational complexity | One repo, one mental model, few deps | Bigger surface (roles, collections, optional components) | **Primary** | Genuine advantage: a small team can hold the primary's whole model in their head — *after* the destructive-re-run habit is fixed |
| Scalability | 3 nodes fixed; num_init_children ceiling | add_pgnode/add_balancer playbooks; pgbouncer processes | **Reference** | Primary saturates at 64 sessions by design |

**Useful ideas to import from the reference:** `synchronous_mode`/`master_start_timeout` variables; `basebackup max-rate`; `namespace:` real key; home-dir pgpass; PgBouncer+HAProxy+vip-manager access layer; scheduled backups with retention ≥3 and S3 repo2; pre-checks role; firewall role; existing-cluster adoption; Molecule/CI skeleton (with an honest skip_list).

**Where the primary is genuinely better:** operational simplicity (one component stack); Patroni self-fencing actually enabled; leader-writability false-positive monitoring; Patroni-authority-guarded pgpool reconciliation scripts; honest recorded failure-injection artifacts; the clean etcd force-reset guard pattern in 02.

---

## 7. Performance and Capacity Assessment (theoretical)

**Connection capacity (repository values).**
- Client ceiling per pgpool instance: `num_init_children = 64` (pgpool 4.7 docs: *the* concurrent client limit; excess connections block, not reject; `listen_backlog_multiplier` default 2 → ~128 queued). VIP-holder effective ceiling: **64 sessions**, ~192 with queue.
- Backend demand: `num_init_children × max_pool = 64 × 4 = 256` worst-case per instance (documented multiplication; realistic 1-user/1-db workloads ≈ 64-128).
- PostgreSQL supply: `max_connections = min(200, max(100, cores×50))` (`03:80-88`) → 150 on a 3-vCPU node. **256 demand > 150 supply** → "sorry, too many clients already" once >~150 backend sockets are held (health checks + sr_check + PCP + archiving consume headroom too). If applications connect to all three pgpool nodes (nothing prevents it), demand reaches 768.
- Conclusion: the access layer is sized for a lab, not "extremely high concurrent connection counts". A telco-grade target (tens of thousands of client connections) requires a multiplexer (PgBouncer-class), which pgpool's one-child-per-session model cannot provide.

**Memory (3 GB lab VMs as recorded; formulas from `03:52-116`).**
- shared_buffers 25% (768 MB) + effective_cache_size 75% (advisory) + work_mem ≈ (RAM×1024×0.25)/(max_conn×2) ≈ 2.6 MB at 150 conns (3 GB host) + wal_buffers ≤ 16 MB + maintenance_work_mem 512 MB spikes + autovacuum 3 workers. Per-child pgpool memory + etcd + Patroni + pgpool + journald share the same 3 GB: no headroom formula exists for the co-located stack (nothing accounts for pgpool's per-child footprint or etcd).
- work_mem multiplication: 64 concurrent sorts × 2.6 MB ≈ 170-330 MB spikes per node — acceptable alone, dangerous when shared_buffers pressure + checkpoint I/O coincide.

**CPU / NUMA.** Nothing in the repo accounts for NUMA, IRQ affinity, or io-scheduler (reference ships `io-scheduler`, `sysctl`, `transparent_huge_pages`, `swap` roles). With etcd+Patroni+pgpool+PG on one 3-vCPU node, Raft fsync latency shares the same disk queue as WAL fsync — production-recommendations.md:7 already advises separating them, but nothing enforces it.

**WAL / checkpoint pressure.** `max_wal_size` formula (RAM×0.05, floored 1 GB, capped 4 GB; `03:73-74`) + `checkpoint_completion_target 0.9` are sane; with 05 enabled, every 16 MB segment triggers an SSH archive-push from the primary (or replica with backup-standby) — archive bandwidth must be measured. `log_per_node_statement=on` + `log_connections=on` (pgpool and PG) add per-statement log I/O under telco throughput (M10).

**Network.** Streaming ×2 replicas + archive SSH + watchdog heartbeat (UDP 9694, 1 s keepalive) + health checks every 5 s ×3 backends ×3 nodes + sr_check every 3 s. Control-plane chatter is negligible; replication + archive dominate and are unbounded (`basebackup` without `max-rate`, M11).

**etcd contention.** Patroni writes the leader key every loop_wait (10 s) and members keys with TTL — trivial. The risk is **latency coupling**, not load: etcd fsync on the same disk as WAL.

**What must be measured before production (no numbers claimed):** sustained write TPS at target session counts (pgbench/pgbench-like through the full access path), replication lag distribution under write bursts, archiving keep-up rate, failover blip under load (the repo has one recorded 8 s switchover blip and a ~50 s VIP blip sample), pg_wal growth during replica outage, and connection-establishment latency at pool saturation.

---

## 8. Theoretical Failure Analysis

| Scenario | Expected behavior (documented + config) | Data safety | Availability impact | Identified weakness |
|---|---|---|---|---|
| Primary crashes (host loss) | Leader key expires ≤30 s → election ≤10 s → new primary; callback signals pgpool; VIP unaffected (watchdog independent); `maximum_lag_on_failover` 1 MB gates candidates | ≤ ~1 MB acknowledged WAL may be lost (async) — recorded artifacts measured 0 under their tests | Writes blocked ≤ ~30-40 s (recorded: <15 s); pgpool health-check detach adds ≤15-20 s reconciliation in parallel | Async durability (C5); failover.sh 50 s poll widens window (M4) |
| One replica crashes | Patroni marks member down; slot retains WAL (no cap); pgpool keeps routing; self-heal restarts local patroni after systemd recovery; rejoin needs `patronictl reinit` (manual policy) | Safe | Minimal (reads lose one node) | Slot WAL growth unbounded during outage (H8); no lag alert while it happens |
| Two DB nodes unavailable | No etcd quorum (2 of 3 co-located members gone) → no leader election, no writes even though one PG is alive | Frozen, safe (no split-brain; watchdog VIP down w/o quorum) | Total outage until a node returns or witnesses exist | Co-located etcd couples node loss to consensus loss (A.15); witness group is opt-in |
| One etcd member down | 2/3 quorum; Patroni retries other endpoints (`03:43-45`); etcd Restart=always; rejoin with derived `existing` state | Safe | None (slightly higher DCS latency) | None material |
| etcd quorum lost | Patroni demotes primary after `retry_timeout`; watchdog resigns VIP (documented); health script fires CRITICAL + alert hook | Committed data intact; unreplicated WAL at risk only if PG itself fails during the window | Writes down cluster-wide (etcd is a write SPOF — repo's own README:20 records this) | No failsafe_mode; single-disk co-location makes disk-full take etcd down with PG |
| Network partition (primary isolated) | Isolated primary loses DCS → softdog reboots it (fencing, `03:359-368`); majority side elects + keeps VIP; pgpool consensus settings (failover_when_quorum_exists/require_consensus, defaults on) gate detaches | No split-brain writes (documented watchdog gating + Patroni demotion) | Majority side: failover blip; minority side: fenced reboot | Fencing depends on world-writable watchdog (H6); recorded kill-9 stale-VIP residue needs manual `ip addr del` |
| VIP holder crashes (pgpool process/host) | Watchdog detects (heartbeat wd_interval 10 s) → quorum re-elects (wd_priority 3/2/1) → new leader brings VIP (arping) | None | Client reconnect blip ~10-50 s (recorded sample: ~50 s); all pooled sessions die | Debian path: escalation can't run `ip addr add` (H4) → **VIP never returns on Debian** |
| Primary + VIP holder fail together | Patroni failover (~30-40 s) + watchdog VIP failover (~10-50 s) in parallel; clients need both new primary and VIP | ≤1 MB async loss window | Writes blocked until both complete (~30-50 s typical) | No documented runbook for the combined case (E.57) |
| pgBackRest host down | Cluster serves traffic; archiving stalls; `pg_wal` grows; nothing alerts (06 doesn't watch WAL/disk) | Committed data safe until disk fills; then PG PANIC → **cluster halt** | Progressive degradation → outage (hours-days depending on write rate) | H8: no cap, no spool, no alert |
| WAL disk fills | PG PANIC when it cannot write WAL; etcd may share the disk (co-located) → consensus loss too | Committed data safe (PANIC, not corruption) | Total outage; recovery requires disk space + service restarts | No disk monitoring/alerts anywhere (E.56) |
| Replica falls behind (>10 MB) | `delay_threshold` should stop read routing — but sr_check user lacks `pg_monitor` (H9) so lag may be unmeasurable; reads can hit stale replica | Writes safe | Stale reads → telco read-after-write violations | H9 + no lag alerting |
| High connection saturation | >64 clients block in queue; >~150 backend conns → primary rejects ("too many clients") | Safe | Connection storms; timeouts cascade | H7 sizing mismatch; no pool-saturation alert |
| Rejoining former primary | pg_rewind (checksums on ✓, wal_log_hints ✓) re-clones diverged WAL; manual `patronictl reinit` policy; reattach timer re-attaches in pgpool after Patroni confirms | Safe (rewind guarded by checksums) | Node out until reinit completes (basebackup without max-rate = I/O hit on primary) | No `remove_data_directory_on_rewind_failure` fallback; rejoin time unbounded/unmeasured |

---

## 9. Alternative Architecture Recommendation (three-node constraint)

**Option A — Patroni + etcd + pgpool-II + keepalived:** keeps the 64-session ceiling and pgpool's statement-parser semantics; keepalived adds a second, weaker quorum protocol (VRRP, committed `auth_pass` in the reference's own template). **Rejected** for telco connection counts.

**Option B — Patroni + etcd + HAProxy + PgBouncer + keepalived:** connection problem solved (HAProxy maxconn ≥10k/listener; PgBouncer 10k clients with transaction multiplexing); role-aware routing via REST health checks; VRRP remains a separate failure domain from etcd. Solid, but the VIP authority is still not the same authority that elects the primary.

**Option C — Patroni + etcd + HAProxy + PgBouncer + vip-manager (recommended):** vip-manager moves the VIP by watching `/service/<scope>/leader` — the *same* etcd key Patroni uses. One consensus authority (etcd), no second quorum protocol, deterministic single VIP owner, ~1 s reaction (`vip_manager_interval: 1000`). HAProxy gives explicit read/write/sync ports with per-endpoint REST health checks and `on-marked-down shutdown-sessions`; PgBouncer provides transaction-mode multiplexing (with `*_direct` ports for session-pinned clients — telco apps that need prepared statements or session GUCs).

| Criterion | Current (pgpool+watchdog) | Option B | **Option C** |
|---|---|---|---|
| High connection counts | 64 hard cap | 10k+ | **10k+** |
| Transaction throughput | One child per session; parser overhead | Multiplexed | **Multiplexed** |
| Connection overhead | High (forked child + backend pool per child) | Low | **Low** |
| Read/write routing | Implicit statement parsing | Explicit ports | **Explicit ports** |
| Multiplexing | Per (user,db) connection cache only | Transaction/session | **Transaction/session** |
| Failover behavior | Custom scripts + watchdog quorum | REST checks + VRRP | **REST checks + DCS-driven VIP** |
| Health checks | health_check/sr_check (privilege-broken) | Patroni REST (role + lag) | **Patroni REST (role + lag)** |
| Session compatibility | Full (one client per child) | Full via `*_direct` | **Full via `*_direct`** |
| Operational complexity | Low (one component) but phantom parts | Medium | **Medium, fewer custom scripts** |
| SPOFs | pgpool-on-VIP-node; Debian VIP path | keepalived VRRP | **etcd (already exists, and can gain witnesses)** |
| 3-node fit | Yes | Yes | **Yes — HAProxy+PgBouncer co-located with Patroni as today** |

**Minimal-change path (answer to the "replace only the access layer" question): YES — keep the Patroni + etcd foundation entirely** (it is the strongest part of the primary repo: fencing, force-reset guard, endpoint redundancy, self-heal). Replace only the pgpool layer with Option C, which is exactly the reference repo's Type-A/B topology with `with_haproxy_load_balancing: true` + `pgbouncer_install: true` + vip-manager. No additional servers are required — HAProxy and PgBouncer co-locate on the three DB nodes exactly as pgpool does today, and the optional etcd-witness group (`hosts.ini.example:9-22`) remains the correct resilience upgrade if a fourth machine ever becomes available (it decouples DCS quorum from DB host loss, which the co-located design cannot fully achieve within three hosts).

If pgpool must be retained short-term, the minimal safe set is: `backend_clustering_mode = streaming_replication` (explicit), `failover_on_backend_error = off`, `reserved_connections ≥ 1`, coherent `max_connections ≥ num_init_children×max_pool + headroom`, `GRANT pg_monitor`, sudo-prefixed VIP commands, and honest removal of the phantom parameters.

---

## 10. Prioritized Remediation Plan

**P0 — must fix before any staging deployment**
1. **Kill destructive re-runs** (C1-C4): guard every purge/wipe in 01/03/05 behind an explicit `fresh_install` confirmation flag; never touch `/postgres/pgbackup`; split bootstrap vs. day-2 config playbooks. *(Reference analog: pre-checks role + idempotent roles.)*
2. **Fix the DCS reset path** (C3): render real `namespace:` or use only 02's `etcd_force_reset`; correct docs (`production-recommendations.md:16`).
3. **Enable `synchronous_mode: true`** (+ decide strict) for the no-acknowledged-loss requirement (C5); expose `synchronous_node_count`.
4. **etcd**: TLS on peer+client, client cert auth (or RBAC), bind client URLs to node IPs (H1); Patroni `etcd3: protocol/cacert/cert/key`.
5. **Patroni REST API**: `authentication:` + TLS, bind node IP (H2).
6. **File modes**: patroni.yml 0600; pgpool.conf/pool_passwd 0640 root:postgres; no password-bearing SQL in /tmp (H5).
7. **Replace phantom parameters** (H3): `backend_clustering_mode = streaming_replication`; delete `wd_quorum_exit`, `pgpool_watchdog.conf`, and the matching docs/blog claims.
8. **Debian VIP path** (H4): sudo-prefixed `if_up_cmd/if_down_cmd/arping_cmd` (sudoers already deployed) or consistent `User=root`; empty `heartbeat_device` when non-root.

**P1 — must fix before production**
9. Access-layer capacity redesign (H7): either migrate to **HAProxy + PgBouncer + vip-manager** (recommended, §9) or coherently resize pool/max_connections with `reserved_connections`.
10. WAL safety (H8): `max_slot_wal_keep_size`, archive-failure spool/alert, WAL+disk alerting in 06 (use `pg_stat_replication`/`pg_replication_slots` probes now that `pg_monitor` is granted).
11. `GRANT pg_monitor TO pgpool` (H9).
12. Backup pipeline (H10): cron/timer full+diff schedule, `repo1-retention-full ≥ 3`, S3/object repo2, scheduled `pgbackrest check`, **quarterly restore rehearsal**, restore runbook.
13. `primary_start_timeout: 30-60` (M5); reduce failover.sh poll (M4).
14. TLS end-to-end (M6) for telco compliance (app→pooler→PG, `hostssl` replication).
15. pgpool non-root (or drop pgpool per #9) + watchdog device 0660 postgres (H6).
16. Firewall rules for 5432/2379/2380/8008/9898/9000/9694/9999 (M7); strong `wd_authkey` (M1); remove `disable_gpg_check` (M8).

**P2 — performance, scalability, operations**
17. `failover_on_backend_error = off`; basebackup `max-rate`; relax Patroni timing margins (M15) after testing.
18. Logging: `log_per_node_statement = off`, `log_min_messages = warning`, logrotate for pgpool/PG/failover logs (M10).
19. Remove `ignore_errors` from user-creation/etcd-verification/stanza tasks; assert outcomes (M12, M14).
20. Add replication-lag, backup-age, connection-saturation alerts to 06 (E.56).
21. Runbooks for: primary+VIP simultaneous failure, partition, slow disk, failover-under-load, DR/restore (E.57).
22. CI skeleton: ansible-lint (honest ruleset) + yamllint + `--syntax-check` + shellcheck in GitHub Actions; fix the 32 ignore-errors and FQCN baseline.
23. Separate etcd/PG disks (enforce what production-recommendations.md:7 advises).

**P3 — optional architectural improvements**
24. etcd witness group (`hosts.ini.example:9-22`) to decouple DCS quorum from DB host loss; etcd snapshot cron.
25. Adopt reference ideas: existing-cluster adoption, add-node playbook, `remove_data_directory_on_rewind_failure`, PMM re-evaluation on a resized host.
26. Git/docs hygiene: rewrite the AI-prompt commit message convention going forward; align README "production-grade" claim with the post-P0 reality.

---

## 11. Static Validation Appendix

Environment: ansible-core **2.16.3** (`/usr/bin/ansible`, matches the recorded lab control node); linters installed into a scratch venv (`lintenv`) to avoid touching the system: ansible-lint **26.11.1** (with its own ansible-core 2.21.7), yamllint **1.38.0**, shellcheck **0.11.0** (shellcheck-py). Primary linted from a scratch copy (`primary-lint/`) with `variables.yaml` + `hosts` synthesized from the committed examples; no repository content was modified.

| Check | Command | Result |
|---|---|---|
| YAML/Ansible syntax | `ansible-playbook --syntax-check -i hosts.ini.example <playbook>` × 9 | **9/9 PASS** (01…07, Optional, site) |
| ansible-lint | `ansible-lint --offline *.yml` | **336 findings**: fqcn ×146, yaml[truthy] ×48, **ignore-errors ×32**, no-changed-when ×15, run-once ×14, risky-file-permissions ×13, line-length ×16, command-instead-of-shell ×8, risky-shell-pipe ×6, trailing-spaces ×6, name/play ×6, EOF-newline ×5, jinja[spacing] ×1, yaml[indentation] ×1, no-handler ×1 |
| yamllint | `yamllint -d '{extends: default, rules: {line-length: {max: 200}, truthy: disable, comments: disable}}' *.yml` (documented relaxed config) | 6 files with errors; substantive: line-length >200 (`04:160,311` region), missing EOF newline (`07:353`) |
| shellcheck (standalone) | `shellcheck -S style files/pgpool_role_signal.sh tests/*.sh` | **SC2153 `pgpool_role_signal.sh:103` — "$MY_IP" unassigned (did you mean MY_IPS?)**; SC2034 unused vars (failover.sh callback params, step4_observer), SC2086/SC2029 quoting in test harness, SC2155/SC2015 minor in txn_workload.sh |
| shellcheck (embedded scripts) | scripts extracted programmatically from playbook `copy: content` blocks (6 scripts) → shellcheck | Only jinja-placeholder false positives (SC1083 on `{{ … }}` in pre-rendered templates) + benign unused-var notes; no real defects beyond those listed in the findings |
| Ansible behavior probe | scratch playbook reproducing `04:20-25` self-referential play vars | Resolves correctly under 2.16.3 (falls through to `vars_files` value) — unusual idiom, **not** a bug |
| Reference lint (fairness) | `ansible-lint` with the repo's own `.config/ansible-lint.yml`; `yamllint -c .config/.yamllint .` | ansible-lint: 48 findings — but 17 are `syntax-check[unknown-module]` + `meta-runtime[unsupported-version]` caused by **my linter's newer ansible-core/collection set, not the repo**; yamllint (own config): **0**. Note the reference's own config `skip_list`s `ignore-errors`, `no-changed-when`, `risky-file-permissions`, `command-instead-of-shell` |
| Molecule/CI inspection | `.github/workflows/` read | Reference: Molecule matrix (debian10-12, ubuntu 20.04/22.04, centos/oracle/rocky/alma 8-9, pg_upgrade, postgrespro), ansible-lint, yamllint, flake8. **Primary: no CI, no tests-of-record for automation** (its `tests/` are live-cluster workload simulators, correctly out of scope for static audit and not executed — they SSH to nodes) |

Tool failures vs. repo errors: the only tool-side artifact was the reference's 17 `unknown-module` hits from lintenv's collection set; everything else executed cleanly. No check is claimed passed that a tool could not run.

---

## 12. Unverified Items and Limitations

1. **All runtime behavior claims** (failover times, watchdog escalation, pool saturation behavior) — recorded operator artifacts (2026-08-12) exist and are cited as *recorded evidence*, but this audit executed nothing live per its constraints. Verification would need a staging cluster with instrumented failover-under-load runs.
2. **Percona's RHEL pgpool build and `pgpool_watchdog.conf`** — zero evidence in upstream source, upstream docs, the 4.7 sample, or public Percona docs that any pgpool build reads this file; RHEL works via the inline duplicate. UNVERIFIED whether a Percona-internal patch exists; the file should be treated as dead config regardless.
3. **Debian-family end-to-end operation** — only the etcd portion has recorded deploy evidence (02 comments, 2026-08-12); no artifact exists for pgpool watchdog/VIP on Debian, and the analysis (H4) predicts VIP-escalation failure there. A Debian staging deploy with a forced watchdog escalation is the decisive test.
4. **Patroni 4.1.3 tolerance of the unknown `dcs_namespace` key** — inferred from the recorded successful clean-slate deploy (validate-config + running cluster) rather than a unit test; confirm by inspecting `etcdctl get --prefix /service/maruf/` on a live cluster.
5. **sr_check/pg_monitor failure mode at runtime** — the privilege requirement is documented; whether pgpool 4.7 degrades delay measurement to "unknown" (vs. erroring) needs a live probe with and without the grant.
6. **`failover_on_backend_error = on` detach-storm behavior** (M3) — documented semantics; frequency under real error patterns needs soak testing.
7. **etcd version actually installed** — distro-managed and unpinned (`dnf: name: etcd`, `01:347-355`); the recorded lab used etcd 3.7-era packages, but a fresh install today takes whatever the repo ships. Pin it (reference pins 3.5.11).
8. **patronictl `list -f json` state strings** (`crashed|stopped|failed`, 06:73-74) — plausible per Patroni's states, not verified against Patroni 4.1.3 output; a live `patronictl list -f json` during an induced crash would confirm.
9. **Reference repo runtime** — its Molecule CI and community usage are recorded evidence of deployability, but this audit did not run Molecule either (it boots containers — outside the permitted scope).
10. **Quantitative sizing** — all capacity numbers are formulas from repository values and documented multipliers; no benchmark numbers are claimed. Required before production: write-throughput vs. session-count curve, lag distribution, archive keep-up rate, and failover blip under load (§7 list).

---

*Audit performed read-only. Neither repository was modified; all linting used scratch copies under `/home/maruf/.hermes/cache/scratch/audit/`. Primary repo state: commit `a563521` (main). Reference repo state: `b665c28` (master, shallow clone).*
