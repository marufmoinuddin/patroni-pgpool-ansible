# Validation status

> What was validated, on which versions, on which date, and with which scenarios. A lab run shows that a scenario worked on those versions at that time; it is not a guarantee for other versions. Items not in this table are listed in [Limitations](../limitations.md), section 3.

All runs: KVM virtual machines, three database nodes (4 vCPU, 4 GB) plus a backup node, CentOS Stream 9, Patroni 4.1.5, etcd 3.5.x, pgpool-II 4.7.3, pgBackRest 2.60.x, one workstation, one virtual network.

| Date | Run | PostgreSQL | TLS | Replication mode | Scenarios run |
|------|-----|-----------|-----|------------------|---------------|
| 2026-12-12 | [Lab 1](lab-1-design-a.md), clean slate | 16 (Percona) | off | not recorded (before the `quorum` default) | switchover (idle, under pgbench), `kill -9` of the primary's postgres, primary power-off, VIP-holder power-off, power-off of the node holding both, standby power-off (`synchronous_mode: true` and `quorum`), primary detached in pgpool, backup, archive check, repository verify and restore test, `site.yml` re-run |
| 2026-12-12 / 13 | Lab 1 follow-up, database re-bootstrapped | 16 (Percona) | off | quorum | switchover and `kill -9` under 5 writes/s, primary power-off with `connect_timeout = 1000` (25.4 s gap), 30 ms and 200 ms added latency, a 100 s watchdog split |
| 2026-12-12 | [Lab 2](lab-2-comparison.md) | 18.7 (Percona) | on | quorum (and an asynchronous comparison) | pgbench synchronous and asynchronous, 120 s primary partition, VIP-holder watchdog split, 70-minute soak with canary and TPC-B |
| 2026-12-13 | [Runbook run](runbook-lab-run.md) | 18.7 (Percona) | on | quorum | replica reinit and rebuild, etcd member replacement, rolling restart under write load, password rotation (`replicator`, `postgres`, application role), leaf certificate rotation, rolling pgpool restart, scratch PITR, full-cluster PITR, restore test |

## What "0 lost acknowledged commits" means

The canary writer (`tests/scripts/canary_writer.sh`) inserts consecutive ids through the VIP, in autocommit mode. An id is **acknowledged** when `INSERT` returned success to the client. After the run, `canary_analyze.sh` reads the table through the same endpoint, on whichever node is then primary, and counts acknowledged ids that are missing. A missing id is a lost acknowledged commit.

Whether that count says anything about durability depends on the replication mode: with asynchronous replication a power-off of the primary can lose acknowledged commits, so a 0 shows that none was lost in that run, not that the design prevents it. The harness writes the mode (`synchronous_commit`, `synchronous_standby_names`) to `mode.log` at the start of every run and `canary_analyze.sh` prints it next to the result. Lab 1's clean-slate run has no such record; read it as a functional failover result.

## Checklist when a version changes

Run after bumping PostgreSQL, Patroni, etcd, pgpool-II, pgBackRest or the OS image, and add a row to the table above.

1. `python3 -m unittest discover -s tests` and `ansible-playbook --syntax-check site.yml`.
2. Fresh deploy with `site.yml`, then `tests/lab/p8_verify.sh` (no drift, all SCRAM).
3. Planned switchover and `kill -9` of the primary under the canary; check `mode.log` and lost = 0.
4. Primary power-off and VIP-holder power-off under the canary.
5. Standby power-off (writes continue under `quorum`).
6. A watchdog split of the VIP holder (one VIP holder, writes refused on the isolated node, equal row counts afterwards).
7. `pgbackrest check`, a full backup, `pgbackrest-restore-test.service` on a replica and on the backup node.
8. A scratch point-in-time restore ([Runbooks](../operations/runbooks.md), section 9b).
