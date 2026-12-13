# Lab evidence: second run, both designs on PostgreSQL 18 with TLS

> Copied from the sibling repository's lab notes. "A" is this repository, "B" is the sibling (Pgpool with manual failover). Raw logs are not published.


Both designs, same VMs, same client VM, same scripts. Design **A** = `patroni-pgpool-ansible` (Patroni + etcd + Pgpool as
pooler only + pgBackRest). Design **B** = this repo (PostgreSQL + Pgpool watchdog/VIP, no automatic promotion).
Lab 1 (PostgreSQL 16/17, no TLS) is `../2026-12-12-lab/SUMMARY.md`. Raw logs are in this directory.

## Fairness rules this time
* **Same replication mode.** Every number below is **synchronous vs synchronous** (A: `synchronous_mode: quorum`, 1 standby;
  B: `pg_sync_replication: true`, `ANY 1` of the other nodes) except the table headed "asynchronous", which is async vs async
  (A: `synchronous_mode: false`, B: `pg_sync_replication: false`). Lab 1 compared B async with A quorum; that was not like for
  like and its read-write numbers should not be compared across designs.
* Same PostgreSQL major version, **18.7** (A: Percona 18.7.1, B: PGDG 18.7), Pgpool-II 4.7.3, CentOS Stream 9, SELinux enforcing,
  4 vCPU / 4 GB nodes, one client VM, TLS required on every client connection (`PGSSLMODE=require`).
* Both clusters ran on the same workstation; benchmarks of one design never overlapped with the other's, except the soak (below).

## Deploy and the defects it found

| | B | A |
|---|---|---|
| Clean deploy, PG 18, no TLS | `site.yml` 263 s, 0 failed (`deploy-B-pg18.timing`) | playbooks 00+01 735 s (slow mirror; includes 09), 02-08 255 s after one fix (`deploy-A-*.log`) |
| Enable TLS on the running/fresh cluster | playbook 14 + `site.yml` 5 min; needed a manual `pg_reload_conf()` and a Pgpool re-attach (defect 3) | needed two code fixes and a re-bootstrap (defects 5, 6, 7) |

First attempt at A's deploy was started concurrently with B's and killed (`deploy-A-pg18.log`, partial); everything was re-run.

| # | Design | Defect found | Fix |
|---|---|---|---|
| 1 | B | **TLS was not implemented** (documented as such) | playbook `14_Generate_TLS.yml`, `tls_enabled`, `tls_node_dir`, `hostssl` lines, `sslmode=verify-ca` for streaming, Pgpool `ssl = on`; render selftest covers both settings |
| 2 | B | **`pg_sync_replication: true` never worked**: `ANY 1 (b-db1, b-db2, b-db3)` is invalid for host names with a hyphen. PostgreSQL logged `invalid value for parameter "synchronous_standby_names"` and kept the old (empty) value, so the cluster stayed asynchronous while the playbook reported success | names are now double-quoted; selftest expects the quoted form. Lab 1 said sync mode had "never been run": this is why |
| 3 | B | Turning TLS on in one `site.yml` run left standbys without `ssl=on` (`pg_hba` already `hostssl`); Pgpool lost the primary and 05 failed | not fixed in code; documented (reload, then `playbook 13 attach`) in `docs/OPERATIONS.md`. A second reload fixed it |
| 4 | B | selftest flagged my comment containing the word that the secrets scan looks for | comment reworded |
| 5 | A | `pg_ssl: true` made Patroni's bootstrap die: `could not load server certificate file "server.crt"`: no `ssl_cert_file/key_file/ca_file` were configured (playbook 09 creates the certificates but nothing pointed PostgreSQL at them) | `03_Configure_Patroni.yml` sets them (`pg_ssl_cert_file` etc., default the node's Patroni REST certificate) |
| 6 | A | Pgpool had `ssl = off` hard-coded, but `pg_ssl` makes every rule `hostssl`, so Pgpool was refused by its own backends | `04_Configure_Pgpool.yml`: `ssl` follows `pg_ssl`, certificates default to the same files |
| 7 | A | `04_Configure_Pgpool.yml` discovered the Patroni leader with plain `http://` and failed with `patroni_restapi_tls: true` (`Could not discover Patroni leader via REST API`) | `https` with `-k` when `patroni_restapi_tls` is on |
| 8 | A | `playbooks/03` refuses to re-run (by design) so recovering from defect 5 needed `-e fresh_install=true` after wiping the data directories | none, by design; noted |

Test coverage for the fixes: B `tests/check_render.py` (variant `sync` now also renders TLS) passes with the other selftests;
A `tests/test_render_templates.py::test_tls_reaches_postgresql_and_pgpool_together` fails on the old playbooks and passes
on the new ones (verified by reversing the patch). B's mutation test only mutates the TLS-off render, so there is no mutation
check for the TLS lines; nothing proves the renderer would catch a regression there beyond the direct assertions.
Verified live on both: `pg_stat_ssl` shows TLSv1.3 on the client to Pgpool leg; on B also Pgpool to PostgreSQL and replication
(`pg_stat_replication` joined to `pg_stat_ssl`: all `t`).
**Not verified:** certificate verification by clients (`verify-full`), TLS 1.2 only clients, certificate rotation/expiry, etcd and
Patroni REST TLS under failure (A had both on for these runs, only exercised implicitly).
`nftables` had to be installed on all six nodes to cut the network (a package added to A's VMs for the test).

## Throughput, 16 clients, 4 threads, scale 10, through the VIP, TLS required

Synchronous (A quorum, B `ANY 1`); `pgbench/bench` directories:

| | B | A |
|---|---|---|
| read-write, 240 s | **528.5 tps**, 30.3 ms, 0 failed (`B/bench`) | 507.3 tps, 31.5 ms, 0 failed (`A/bench`) |
| select-only, 180 s | **12 272 tps**, 1.30 ms | 10 066 tps, 1.59 ms |
| `select_cnt` per node after both runs | 576k / 674k / 1080k | 706k / 778k / 444k |

B without TLS on PostgreSQL 18, asynchronous (`B/plain-S-60s.txt`, one 60 s run): select-only 16 291 tps, 0.98 ms, so TLS cost
about a quarter of B's read throughput in that single comparison (not repeated; A has no non-TLS PG 18 number).

Asynchronous (A `synchronous_mode: false`, B `pg_sync_replication: false`), read-write 240 s, fresh `pgbench -i`, `async/A`, `async/B`:

| | B | A |
|---|---|---|
| read-write, 240 s | 757.4 tps, 21.1 ms, 0 failed | **821.5 tps, 19.5 ms**, 0 failed |

So the order flips between modes: synchronous B is 4 % ahead (528 vs 507 tps), asynchronous A is 8 % ahead (822 vs 757 tps). With one run per
cell and no variance estimate, treat both as "about the same"; the robust finding is that synchronous replication costs each design about a
third of its write throughput (B 757 to 528, A 822 to 507 tps, i.e. -30 % and -38 %).

Single runs; run-to-run variance unknown. A difference of a few percent is not a result.

## Network partitions and the Pgpool watchdog split

Method: one node is cut off from the **other two database nodes** only (`nft` drop both directions on that node, 120 s, then
removed); the client VM and the control host still reach it. Canary 5 inserts/s through the VIP with a 10 s client timeout,
split-brain probe 1/s on all three nodes, one event at a time. `B/<event>/summary.txt`, `A/<event>/summary.txt`. Sync mode.

| Event | B | A |
|---|---|---|
| **Primary cut off** | VIP moved within 20-60 s; the primary stayed up but could not commit (sync); Pgpool marked it down. **No acknowledged write from the cut until the end of the run (218 s, measured when the run was analysed)**, including 90 s after the heal; 494 failed attempts; 0 lost; 0 split-brain samples. Resumes only when an operator attaches/promotes | **write gap 22.2 s**, 6 failed attempts, 0 lost, 0 split-brain samples. The isolated leader was reset by the watchdog (SSH refused at +20 s; `last reboot` on it shows a boot 19 s after the cut; the softdog is A's fencing), a standby took over, the old leader rejoined as a replica after the heal |
| **Pgpool VIP holder cut off** (watchdog split; B: a standby, A: a standby) | **61.1 s** gap, 13 failed, 0 lost, 0 split-brain; VIP held by one node at each sample; the cut-off node stayed `down` in Pgpool until `playbook 13 attach` | **30.5 s** gap, 32 failed, 0 lost, 0 split-brain; **both the isolated node and the new holder carried the VIP at the +20 s sample** (about 30 s window of two VIPs), one at +60 s and after the heal; no operator action |

Without a client-side timeout (single hung `psql`): B's canary stayed stuck for the whole run in both events
(`B/*-noclienttimeout`); the 10 s limit is what made the gap measurable. Applications need their own timeouts.
Invalid first attempts are kept: `B/primary-iso-INVALID-nft-syntax` (nft rule did not parse, nothing was cut) and
`A/vipholder-iso-INVALID-victim-was-not-vip-holder` (the leader held the VIP, the script isolated a different node; redone after moving
the VIP with a Pgpool restart). A's "node=" pool lines at the end of A's summaries are B's pool (a lab-script constant) and are ignored.
The analyzer originally reported "max write gap 0.3 s" for a hung writer; it now also prints the time since the last acknowledged
write ("trailing no-ack", `scripts/canary_analyze.sh`).

## Soak: 70 minutes, both designs at once

Per design: canary 5 inserts/s + split-brain probe + pgbench TPC-B at a fixed 100 tps (8 clients, TLS), memory/connections/disk
sampled every ~45 s (`soak/samples-*.csv`, `soak/result-*.txt`, `soak/pgbench-*.txt`). Both designs ran at the same time on one
workstation, so absolute latency is affected; the comparison is of stability, not speed.

| | B | A |
|---|---|---|
| Acknowledged canary writes / failed / lost | 15 524 / 0 / 0 | 15 499 / 0 / 0 |
| Split-brain samples | 0 | 0 |
| Longest gap between acknowledged writes | 0.48 s | 0.53 s |
| pgbench (100 tps target) | 99.57 tps, 28.4 ms, 0 failed | 99.61 tps, 31.5 ms, 0 failed |
| Memory available per node, first vs last 10 % of samples | 1799 to 1778, 1835 to 1827, 1831 to 1825 MB | 1630 to 1607, 1505 to 1487, 1380 to 1374 MB |
| Swap used | 0 | 0 |
| Pgpool RSS growth | none (369-578 MB sum of processes) | none (525-1043 MB) |
| Client connections on the servers (steady) | 33 | 82-84 |
| Data directory | grew with the load (pgbench + canary), no runaway | same |

70 minutes is a stability smoke test, not a soak in the operational sense: leaks or bloat that need days, `autovacuum` at scale,
log rotation, certificate expiry and WAL/archive behaviour are not covered.

## What was NOT verified
* Debian/Ubuntu, RHEL proper, PostgreSQL 16/17 for the TLS/partition/soak runs, other Pgpool versions.
* TLS: `verify-full`, TLS 1.2 clients, certificate rotation and expiry, TLS between Pgpool nodes (watchdog) and PCP; A's etcd/Patroni
  REST TLS under failure.
* Partitions other than "one node cut from its two peers": asymmetric/one-way loss, packet loss and latency, partitioning the client from
  the VIP, a 2-2 or 1-1-1 split, and the effect of a partition during a switchover or backup.
* B: what an operator does during a partition (the primary-cut-off run ended with the cluster still without a primary in Pgpool; playbooks
  11/13 were run afterwards only to restore the lab, untimed).
* A loaded primary losing power under asynchronous replication (lost-commit count could be above 0); synchronous failover under load.
* Human reaction time. Variance: every event ran once (partitions) or twice (benchmarks); the gaps (22 s, 30 s, 61 s) are single observations.
* Soak longer than 70 minutes, autovacuum/bloat, log rotation, disk-full behaviour, backups during the soak (A's pgBackRest was not run in this lab).
