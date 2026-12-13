# Lab evidence: design A (this repository), first real-cluster run

> Copied from the maintainer's lab notes on 2026-12-13. The raw logs it mentions (deploy logs, canary output) are not published; the numbers in the tables are the record.


First real-cluster run of the playbooks after the autotune, SCRAM and pooler-only work.
Raw logs: `.internal/lab-run-1/` (deploy logs L1–L9, per-event analysis, node-side logs).

## Environment

| | |
|---|---|
| Hypervisor | KVM/libvirt on the maintainer workstation, VMs from `terraform-libvirt` |
| DB nodes | db1–db3, 4 vCPU, 4 GB RAM (3650 MB usable), 30 GB disk, 192.168.122.160–162 |
| Backup node | db-backup, 2 vCPU, 2 GB RAM, 192.168.122.163 |
| OS | CentOS Stream 9 |
| Software | Percona PostgreSQL 16.16, Patroni 4.1.5, etcd 3.5.35, pgpool-II 4.7.3, pgBackRest 2.60.1 |
| Control node | ansible-core 2.22.1 (2.16 checked offline only) |

## Bugs the lab found (all fixed in the repository)

| # | Where | Symptom | Fix |
|---|-------|---------|-----|
| 1 | calculator | A 4 GB VM reports 3650 MB, below the 4096 MB floor: refused | floor 3584 MB |
| 2 | calculator | At 3650 MB the worst-case memory check refused the host | work_mem and maintenance_work_mem shrink to fit |
| 3 | 00 | `sudo: a password is required` (ansible.cfg turns become on, the local play needs none) | `become: false` on the local play |
| 4 | 02 | etcdctl endpoints rendered `http192.168...`; the check was `ignore_errors`, so it "passed" | URL fixed; checks retry and fail |
| 5 | 03 | `'scope' is undefined` | `scope` set from `patroni_scope` |
| 6 | 04 | pgpool refused to start: `has_setuid_bit: command '/usr/sbin/sudo' not found` | VIP commands use `/usr/bin/sudo` |
| 7 | 04 | VIP never came up: `CapabilityBoundingSet` broke sudo | bounding set removed |
| 8 | 04 | pgpool_admin and health-check roles never created (`/tmp/*.sql` unreadable, error ignored) | SQL on psql stdin, no files, errors fatal |
| 9 | 05 | `hostvars[x]['ansible_facts.default_ipv4']` is not a key | `['ansible_facts']['default_ipv4']` |
| 10 | restore test | size check failed on a fractional kB value; restored copy refused its first connection | `::bigint`; retry loop |
| 11 | 04 | application roles could not log in through the VIP (not in `pool_passwd`) | `pgpool_app_users` |
| 12 | 04 | `auto_failback` never re-attached standbys | `backend_application_nameN` |
| 13 | 04 | after Patroni restarted the primary in place, pgpool kept it detached for 60 s, then for good | 5 s timer re-attaches the confirmed Leader |
| 14 | 04 | `search_primary_node_timeout = 60`: pgpool's main process handles no re-attach while it searches | 10 s |
| 15 | 03 | losing the sync standby stalled writes for 26 s (`synchronous_mode: true`) | `synchronous_mode: quorum` (default now) |
| 16 | 03 | a pgpool node that lost power left half-open connections on the servers for 2 hours; the new primary refused pgpool (`remaining connection slots are reserved`) | `tcp_keepalives_*` (idle 30, interval 5, count 3) |
| 17 | 04 | `connection_life_time = 0` kept idle pooled connections forever | 120 s |
| 18 | canary script | `psql` exits 0 on an SQL error, so read-only errors counted as acknowledged | `ON_ERROR_STOP=1` |
| 19 | verify script | used the local user and opened many ssh sessions | root, one shared connection |
| 20 | 05 | after the database was re-bootstrapped the repository still held the old stanza; `stanza-create`, `backup` and `check` failed, were `ignore_errors`, and the play reported success with no backup | the three run, then the play fails with the cause and the `stanza-upgrade` hint; `stanza-upgrade` tested on the lab (check and full backup pass afterwards) |

Tried and reverted: `wd_heartbeat_deadtime = 10` (default 30) did not shorten the VIP move (22–29 s
either way), so the defaults stay.

## Deployment

- Clean-slate `site.yml` on freshly created VMs: `failed=0` on every node (`L8-clean-site-b.log`).
  The first attempt stalled on a very slow Percona mirror and was restarted; nothing in the
  playbooks was at fault.
- Re-running 01, 02, 04, 05, 06 and 08 on the running cluster is safe. Re-running 03 is refused on
  purpose (bootstrap guard).
- Derived values equal live values on every node, no `pending_restart`, no drift, huge pages in use
  (589 allocated, about 110 used), `All login roles use SCRAM`.
- pgBackRest: stanza, full backup, archive check, repository verify and the replica restore test all
  pass; nothing is left in `/var/tmp`.
- Changes made after the clean-slate run (quorum default, keepalives, `connection_life_time`,
  search timeout) were first applied to the running cluster by hand, then **verified by a fresh
  bootstrap**: `03 -e fresh_install=true` on the live VMs (rc=0, 45/40/40 ok, 0 failed) gave
  `synchronous_mode: quorum`, `synchronous_node_count: 1`, `tcp_keepalives_*` in the DCS,
  `synchronous_standby_names = ANY 1 (db2,db3)`, a Leader and two Quorum Standbys. Then 04, 05
  (after `stanza-upgrade`, see bug 20), 06 and 08 all ran with 0 failed; `p8_verify.sh` 0 FAIL,
  no drift, through-VIP login works with pgpool showing 1 primary and 2 standbys. pgpool needs
  about a minute after play 04 before the watchdog has the VIP up. Logs `L10-rebootstrap-*.log`.
  One quick switchover (db1 to db2) through the VIP on the re-bootstrapped cluster, 5 writes/s for
  70 s: 214 acknowledged, 16 failed attempts (about 3.5 s), rows in the table 216 (at least the
  acknowledged ones; the writer's gap timer did not work because `bc` is not installed on the VMs,
  so the figure is from the failed-attempt count). Then `kill -9` of the Leader's postmaster on the
  re-bootstrapped cluster (Patroni restarted it in place, same timeline): 220 acknowledged, 22 failed
  attempts (about 5 s), table rows 436 = every acknowledged write, pgpool back to 1 primary and 2
  standbys all `up` without intervention. Power-off tests were not repeated on the re-bootstrapped cluster.

## Failover (canary through the VIP, 5 writes/s, split-brain probe on all three nodes)

| Event | Client-visible write gap | Notes |
|-------|--------------------------|-------|
| Clean switchover, idle | 3.4–4.2 s | standbys re-attached by `auto_failback` in about 11 s (only after fix 12; before it they stayed detached) |
| Clean switchover, pgbench 16 clients | 4.2 s | |
| `kill -9` postgres on the primary (Patroni restarts it) | 5.8 s | |
| Primary detached in pgpool while healthy | 12 s | was 60 s before fix 14 |
| Power-off of the primary VM | 26–28 s | election takes about the Patroni ttl |
| Power-off of the node holding the VIP and the primary | 22–28 s | VIP moved to another watchdog node |
| Power-off of the VIP holder (not the primary) | 22–29 s | watchdog detection and VIP move dominate |
| Power-off of the sync standby, `synchronous_mode: true` | 26.5 s | writes stall until Patroni picks a new sync standby |
| Power-off of a standby, `synchronous_mode: quorum` | 2.5 s | |

Lost acknowledged commits: **0** in every run (6139 acknowledged in the last run, across switchovers,
crashes, three power-offs and a VIP move). Split-brain samples: **0**. "Acknowledged" means the canary's `INSERT` (autocommit) returned success through the VIP; after the run `canary_analyze.sh` reads the table through the same endpoint, on the then-current primary, and counts acknowledged ids that are missing. The replication mode of this clean-slate run was not recorded (it predates the `quorum` default), so treat 0 lost as a functional failover result. The durability evidence is [lab 2](lab-2-comparison.md), which states the mode (quorum sync) for the partition and the 70-minute soak.

pgbench (16 clients, scale 10, through pgpool, 4 vCPU nodes): about 570 tps, 28 ms average, no
failed transactions until the switchover cut the run.

Memory under that load: 12–14 MB average RSS per backend (the calculator assumes 10 MB of private
memory; RSS includes shared pages), 1.5–1.7 GB available per node, no swap.

## Follow-up, 2026-12-13 (cluster now PostgreSQL 18.7 with TLS, redeployed by the comparison lab)

- **`connect_timeout = 10` was a bug** (pgpool reads milliseconds). With 10, adding 30 ms of latency to one healthy standby made pgpool
  mark it down within 10 s; it came back by `auto_failback` once the delay was removed. With `connect_timeout = 1000`, 30 ms and 200 ms of
  added latency (40-50 s each) left all backends `up`. Power-off of the primary VM with the new value: 25.4 s maximum write gap, 14 failed
  attempts, 243 acknowledged (before: 26-28 s).
- **Watchdog split, VIP holder (a standby) cut off from both peers for 100 s** (iptables, client VM probing every 3 s): VIP unreachable
  about 39 s, then served by another node. One VIP holder at every sample (no dual VIP this time; lab 2 saw one at +20 s). Writes sent
  to the isolated node's pgpool were refused with `cannot execute INSERT in a read-only transaction` for the whole cut, then accepted
  after the heal; row count equal on both surviving nodes (371 rows, 371 distinct ids); the isolated node's monitor reported
  `etcd quorum lost`, `no Patroni leader`, `pgpool watchdog quorum lost`.
- A `vip_without_quorum` health check was tried and removed: the VIP is released within a few seconds of quorum loss, shorter than the
  health script's run time, and the existing CRITICAL lines already fire on the isolated node.
