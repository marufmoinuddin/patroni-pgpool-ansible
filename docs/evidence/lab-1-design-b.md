# Lab evidence: design B (sibling repository, Pgpool with manual failover), first run

> Copied from the sibling repository's lab notes. In this file "this repo" means design B. Raw logs are not published.


First run of this repository on real VMs. It was benchmarked with the same method as the sibling
design (Patroni + etcd + pgpool pooler-only + pgBackRest, "design A", lab run 1 of 2026-12-12), so
the two can be compared in
`patroni-pgpool-ansible/docs/concepts/choosing-a-design.md`. Everything below was measured; what was
not measured is listed at the end. Raw logs are in this directory (paths in brackets).

## Environment

| | Design B (this repo) | Design A (baseline, not re-run) |
|---|---|---|
| Hypervisor | KVM/libvirt on one workstation, VMs from `terraform-libvirt` | same host |
| DB nodes | `b-db1..3`, 4 vCPU, 4 GB (3650 MB usable), 30 GB, 192.168.122.170-172 | `db1..3`, same size |
| Load/probe VM | `b-client`, 2 vCPU, 2 GB (pgbench, canary writer, split-brain probe, reader probe) | `db-backup` VM |
| VIP | 192.168.122.210 | .200 |
| OS | CentOS Stream 9, SELinux enforcing | same |
| Software | **PostgreSQL 17.12 (PGDG)**, Pgpool-II 4.7.3 | **Percona PostgreSQL 16.16**, Patroni 4.1.5, etcd 3.5.35, pgpool 4.7.3, pgBackRest 2.60.1 |
| Replication | asynchronous (the repo's default) | `synchronous_mode: quorum` |
| Control node | ansible-core 2.22.1 | same |

`pg_version` is a variable in `variables.yaml` (default 17); a PG 16 deployment was **not** run in this lab.
Both repos' VMs ran at the same time on the host; no benchmark ran concurrently with another.

## 1. Deploy

Clean slate: three freshly created VMs, `site.yml` playbook by playbook (`timings.log`,
`deploy-clean-*.log`):

| Playbook | Seconds |
|---|---|
| 01 Install | 192 |
| 02 Configure Postgres | 39 |
| 03 Replication | 60 |
| 04 Pgpool | 101 |
| 05 Verify | 30 |
| **Total** | **422 s (7 min)**, 0 failed |

Second `site.yml` run: **changed=0** on all three nodes, 188 s (`deploy-rerun-site.yml.log`); after the last
fixes, again changed=0, 179 s (`deploy-rerun-site-final.log`). Design A's clean-slate run took 1532 s on
a slow mirror; the mirror speed differed, so the two durations are not a fair comparison of the designs.

### Defects the lab found, all fixed in this repo (selftests pass: 15/15 static and 16/16 render mutations caught)

| # | Where | Symptom | Fix |
|---|---|---|---|
| 1 | 01 | CentOS Stream reports an empty `$releasever_minor`: PGDG repos point at `rhel-9.-x86_64` (404, "Failed to download metadata for repo 'pgdg-common'") | repo files rewritten to the major-release path when the OS has no minor release |
| 2 | 01 | `No package pgpool-II-pg17 available`: the RPM is `pgpool-II` (+ `pgpool-II-pcp`) | package names fixed |
| 3 | 01 | `nothing provides libmemcached` (needed by the Pgpool RPM; lives in CRB on EL9) | `enablerepo: crb`, variable `pg_rhel_deps_repo` (RHEL proper uses `codeready-builder-for-rhel-9-x86_64-rpms`); extensions package dropped (unused) |
| 4 | platform.yml | `Could not find the requested service pgpool`: the unit is `pgpool-II` | service name fixed |
| 5 | 03 | `Destination directory /etc/systemd/system/postgresql-17.service.d does not exist` on every standby | directory created |
| 6 | 12 | `rebuild_method=rejoin` of a returned old primary: the "shut down cleanly" guard reads `pg_controldata` *after* the playbook has stopped PostgreSQL itself, so it always passed; the rejoin then failed after 188 s on the diverged timeline | a node running as a primary is refused up front |
| 7 | 10 | shrinking `max_connections`: the first standby restart failed (`max_connections = 100 is a lower setting than on the primary server, where its value was 120`) and the node stayed down until fixed by hand | wait for the standby to replay the primary's parameter change before restarting it (verified: the wait loop ran, shrink succeeded with 0 failed writes) |
| 8 | pg_config | no `tcp_keepalives_*`/`tcp_user_timeout`: connections of a powered-off Pgpool node stay on the servers (see section 4g) | `tcp_keepalives_idle/interval/count = 30/5/3` and `tcp_user_timeout = 30s` (variables `pg_tcp_*`), render checker + mutation tests |

Not a repo defect but found: design A's `tests/scripts/canary_analyze.sh` pipes numerically sorted lists
into `comm` (needs byte order) and parses the writer's "stopped" line as an id; it reported 53 "lost" commits that
were present. A fixed copy is in `scripts/canary_analyze.sh` (design A's copy was left untouched). The first
analysis of event (a) in `events/a-switchover/summary.txt` shows the false positive; `analysis.txt` is the corrected
one. Also: design A's `pgpool.conf` sets `connect_timeout = 10`, which Pgpool reads as 10 **milliseconds**
(this repo uses Pgpool's default, 10000); that probably explains part of A's much faster dead-node detection
and is worth a look in design A (not tested here).

First-attempt logs of the failed deploys are in `01-first-attempts-bugs/`.

## 2. Sizing and memory

* Derived values equal live values on every node (`sizing-live.txt`; playbook 05 asserts it and passed):
  `shared_buffers` 1167368 kB, `max_connections` 100, `work_mem` 5 MB, `effective_cache_size` 3 GB, 589 huge pages,
  `huge_pages_status = on` (used), `pending_restart = 0`, Pgpool `num_init_children` 32, `max_pool` 2.
* Idle footprint per node (`idle-components.txt`; PSS does not double count shared memory):

| | procs | RSS | PSS |
|---|---|---|---|
| B: postgres | 8-11 | 84-117 MB | 18-21 MB (plus 1.15 GiB shared buffers in huge pages) |
| B: pgpool | 45 | 340-381 MB | 143-151 MB |
| B: Patroni / etcd | none | | |
| A: postgres | 7-12 | 74-122 MB | 17-21 MB |
| A: pgpool | 92-93 | 494-613 MB | 148-195 MB |
| A: Patroni | 1 | 41-42 MB | 34-35 MB |
| A: etcd | 1 | 76-83 MB | 76-83 MB |

  `free -m` available at idle: B about 1850 MB, A 1680-1765 MB (`idle-components-designA.txt`, read-only
  measurement taken after A's select-only run).
* During the read-write run (`pgbench/rw-memory.txt`): average RSS per client backend 14 MB on the primary
  (28 backends) and 11 MB on the standbys (25), MemAvailable never below 1830 MB, swap 0 on all nodes (A: 12-14 MB,
  1.5-1.7 GB available).

## 3. Speed (16 clients, 4 threads, scale 10, through the VIP, from the client VM)

| Test | B | A |
|---|---|---|
| read-write, 240 s | **864.6 tps, 18.5 ms**, 0 failed (`pgbench/rw-16c-240s.txt`) | ~570 tps, 28 ms (baseline) |
| select-only, 180 s | **15334 tps, 1.03 ms** (`pgbench/select-only-16c-180s.txt`) | 12943 tps, 1.23 ms (`pgbench/A-select-only-16c-180s-via-b-client.txt`) |
| select_cnt per node, -S | 828k / 992k / 934k (30 / 36 / 34 %) | 753k / 566k / 1005k (32 / 24 / 43 %) |

Caveats: A commits synchronously to one standby (quorum), B asynchronously, and the server versions differ (16 vs 17),
so the read-write difference is **not** a Pgpool-versus-Pgpool result and must not be read as "B is 50 % faster".
In the read-write run all `SELECT`s inside the transactions went to the primary (206451 on node 0, 2 elsewhere), as
Pgpool intends. The select-only run for A used the same client VM and the same pgbench 17 binary as B; the
pgbench tables were created in A's `postgres` database for the run and dropped afterwards.

## 4. Failover events (canary 5 inserts/s with `ON_ERROR_STOP=1`, split-brain probe 1/s on all nodes, one event at a time)

"Gap" = longest time between two acknowledged writes; "failed" = failed attempts. Per-event evidence:
`events/<event>/summary.txt`, `pcp-*.log` (Pgpool's view of the backends, 1 Hz, per node), `run-*-canary.tar`
(acked/failed/split-brain logs), playbook logs.

| Event | Write gap | Failed | Lost acked | Split-brain samples | Design A |
|---|---|---|---|---|---|
| a. planned switchover (playbook 11 took **43.4 s**; rejoin of the old primary with playbook 12 **36.0 s**) | 5.49 s | 39 | 0 | 0 | 3.4-4.2 s |
| b. `kill -9` postmaster of the primary | 7.53 s | 5 | 0 | 0 | 5.8 s |
| c. power off the primary VM, operator runs playbook 11 | 68.4 s (see below) | 6 | 0 | 0 until d | 26-28 s, automatic |
| d. old primary powered back on | no client effect | | 0 rows only on it | **125** (about 2 min 14 s until I stopped it) | 0, rejoined automatically |
| e. power off the VIP holder (not the primary) | **52.2 s** | 12 | 0 | 0 | 22-29 s |
| f. power off a standby | writes **31.9 s** (starting 26 s after), reads 57.7 s | 15 | 0 | 0 | 2.5 s (quorum) |
| g. power off the VIP-holding Pgpool node under load | 42.5 s / 57.9 s / 59.7 s (three runs) | 24 / 27 / 44 | 0 | 0 | n/a (no equivalent number in the baseline) |
| rolling restart (playbook 10), max_connections up / down | 1.3 s / 1.3 s | 0 / 0 | 0 | 0 | not applicable |

After every event the rows in the canary table were >= the acknowledged writes (lost = 0 in all runs; for g2
the client script's own numbers mixed two runs and were recomputed in `events/g2-*/analysis-g2-corrected.txt`).

### b. kill -9 of the postmaster
The PGDG unit has `Restart=on-failure` (5 s), so systemd restarted PostgreSQL by itself (crash recovery ~2 s,
active again 7 s after the kill). Pgpool never marked the backend down (the health check's retries covered it),
writes resumed on their own, the operator does nothing. Design B therefore does restart a crashed primary in place,
but through systemd, not through a cluster manager.

### c. power off the primary, manual promotion
Nothing was promoted automatically (as designed). Pgpool marked the primary down 57 s after the power-off (health
check: period 10 s, timeout 20 s, 3 retries x 5 s); the VIP's clients hang then fail. I simulated a vigilant operator who starts the
failover **45 s** after the failure (human reaction time is not measured, is unbounded, and is excluded from the playbook
time). Playbook 11 (`old_primary_fenced=yes`) promoted the most advanced standby; writes were back **22 s** after the
playbook started (68.4 s after the power-off in total) and the playbook finished after 40.3 s. Zero acknowledged commits were
lost because both standbys had replayed the same LSN (idle async cluster): a loaded primary losing power *can* lose
commits with asynchronous replication; this was not measured.

### d. the old primary returns (the safety test)
Powering the VM back on started PostgreSQL by itself: **a second writable primary on an old timeline (2, the new primary
is on 3)**. Nothing stopped, fenced or rejoined it. Pgpool kept it out (`pgpool_status` still recorded it as down), so
VIP clients never reached it (rows on the old primary were a strict subset of the new primary's: 0 rows only on it), but
the direct-connection probe saw two writable servers for about 2 min 14 s, ending only when playbook 12 stopped it.
Playbook 05 reports it ("Primaries: b-db1,b-db2 ... More than one primary is a split brain"), exit 2. Recovery:
`rejoin` was refused only after 188 s (defect 6, fixed: now refused at once); `basebackup` rebuild took **40.2 s** for a 170 MB
database. There is no `pg_rewind` path. Manual steps for the whole incident: decide, fence, playbook 11, playbook 12
(+ 05 to verify) and, in a real incident, the human reaction time.
Design A: the old node rejoined as a replica automatically, 0 split-brain samples.

### e/f/g. dead nodes that are not the primary
A silently dead node makes Pgpool wait: every session touching it pays `connect_timeout` (10 s) and the health check
(timeout 20 s). Observed: VIP holder 52 s (e) and 42-60 s (g); a standby stalls **both reads and writes** for about 32 s
(f). The tuned profile (`health_check_period 5`, `timeout 5`, `retry_delay 1`, `connect_timeout 2000 ms`) measured:
standby power-off, write gap <= 1.3 s over the whole run, 0 failed attempts, reads stall 13.5 s (`events/f-standby-tuned`);
VIP holder 38.0 s (`events/e-vip-holder-tuned`). It was reverted afterwards: not the default (a false "down" has a
price when nothing re-attaches backends by itself). After a node returned, its backend stayed `down` in Pgpool until
`13_Pgpool_Node_Control -e pool_action=attach` (21 s).

### g. connections left behind by a dead Pgpool node
With the original configuration (no keepalives, OS default 2 h; `events/g-pgpool-node`): 32 sessions of the dead node
stayed on the primary 6 minutes later (12 `idle in transaction`, 9 `active` waiting on `transactionid`, in
retransmission), a `pgbench -c 32` through the new VIP holder did not finish within 8 minutes (killed; primary at
96 client backends of `max_connections` 100) and had to be cleaned with `pg_terminate_backend`. No "remaining
connection slots are reserved" line was found in the PostgreSQL or Pgpool logs, so exhaustion of the slots is *not*
proven to be the mechanism; the hang coincided with the leftovers and disappeared with them. With keepalives
30/5/3 alone (`events/g2-*`) 29 sessions were still there minutes later: they were retransmitting, and keepalives never
run while data is in flight. With `tcp_user_timeout = 30s` added (defect 8; `events/g3-*`): 13 left after 40 s, none a
minute later, and the new `pgbench -c 32` ran to completion (1215 tps, 0 failed).

## 5. Extras

* **Rolling restart (playbook 10 `apply_restart=true`)**: keeps writes available. Growing `max_connections` 100 to 120:
  wall 64 s, longest write gap 1.3 s, 0 failed attempts; shrinking: 69 s, 1.3 s, 0 failed (after fix 7; before it the first
  run of the shrink left a standby down, `events/r-rolling-restart`).
* **Read-only `05_Verify_Cluster`**: passes on the healthy cluster (end of `deploy-rerun-site-final.log`); fails with a clear message
  with two primaries (`events/cd-poweroff-primary/playbook05-two-primaries.log`).
* **Backups**: none in this design. `docs/OPERATIONS.md` says "use pgBackRest, `pg_basebackup` plus WAL archiving, or your
  platform's tooling, from a standby, and test the restore"; `archive_mode` is `off` and no variable enables it, so
  point-in-time recovery needs the operator to add archiving themselves. Not tested.

## What was NOT verified

* Debian/Ubuntu VMs (the earlier Docker run was Debian 12 containers), RHEL proper, other CentOS/Alma/Rocky minors,
  PostgreSQL 16 or 18, Pgpool-II other than 4.7.3.
* TLS (not implemented), network partitions (only power-offs and `kill -9`), a watchdog split, packet loss.
* Acknowledged-commit loss on a *loaded* primary that loses power (async replication: possible; the cluster was idle and the
  standbys caught up in event c), synchronous replication (`pg_sync_replication: true`), `pg_rewind`.
* Long soak: every benchmark was 3-4 minutes, every event was run once per variant (g three times, e and f twice with
  different settings), so run-to-run variance is unknown (the g runs alone span 42-60 s).
* Reads during event e with default settings: the reader probe was started without its connection environment, so its
  numbers in `events/e-vip-holder/summary.txt` (1131 "failed") are invalid and ignored; reads are valid for f, e-tuned and the
  rolling restarts only.
* The hosts-level effect of two lab clusters sharing one workstation.
* Human reaction time (the 45 s in event c is a placeholder, not a measurement).
* Design A was not re-run apart from the select-only test and a read-only memory snapshot; its numbers are the baseline.
* The scripts in `scripts/` were used from the client VM through ssh; the lab ran on one workstation with one hypervisor
  network (no cross-site latency).
