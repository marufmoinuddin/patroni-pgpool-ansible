# Limitations

> **Scope:** What this repository does not do, what has not been run on a cluster, and the behaviours you should plan around. Everything else in the documentation describes what was implemented and measured.

---

## 1. Not implemented

| Item | Detail |
|------|--------|
| **HAProxy + PgBouncer access layer** | pgpool-II is the access layer. Replacing it is not implemented; whether it should be replaced is a decision for your own measured baseline. |
| **Requirements sheet, baseline, chaos campaign, pilot** | Lab work you run yourself before production. |
| **PMM monitoring** | Play 07 exists but `site.yml` does not import it. |
| **Major PostgreSQL version upgrade** | Not covered by the playbooks. Minor updates follow the rolling restart in [Runbooks](operations/runbooks.md), section 5. |
| **Changing a node's name or IP** | Not covered (pgpool backends, etcd peer URLs, `pg_hba`, the pgBackRest configuration on the backup node). |
| **A second site / cross-site replication** | Not covered. |
| **Non-root SSH users** | Root SSH access is the supported path; a sudo user has not been tried. |
| **ansible-lint** | About 300 findings remain; they are visible in the advisory CI job. |

## 2. Behaviour to plan around

| Behaviour | What it means for you |
|-----------|-----------------------|
| **Playbook 03 is a bootstrap playbook.** | On a node that already has Patroni it refuses to run. Live changes go through `patronictl edit-config` ([Runbooks](operations/runbooks.md), section 4). |
| **Playbook 02 cannot add a replacement etcd member to an existing cluster.** | It renders `--initial-cluster-state new` when the data directory is missing. Add the member by hand ([Runbooks](operations/runbooks.md), section 7). |
| **etcd quorum loss makes the cluster read-only.** | No leader, no split-brain, no data loss, but no writes until quorum returns. Dedicated or 5-node etcd keeps quorum independent of the database hosts ([Resilience](concepts/resilience.md)). |
| **The VIP in a watchdog split.** | A VIP holder cut off from both peers leaves clients without an endpoint for about 30 - 40 s, and a short double VIP is possible. Applications must reconnect and retry; alert on `sum(vip_present) > 1` ([Resilience](concepts/resilience.md)). |
| **VIP move after losing its holder: 22 - 29 s.** | It comes from pgpool's watchdog detection plus the move. Shortening `wd_heartbeat_deadtime` gave the same result, so it is not tuned. |
| **Patroni failover is not instant.** | Power-off of the primary: about 25 - 28 s (`ttl` + `loop_wait` + promotion + pgpool re-attach). |
| **pgpool timeouts are milliseconds.** | `connect_timeout = 10` means 10 ms and marks a healthy standby down under a little added latency. This repo uses 1000. |
| **Self-heal timers restart a hand-stopped Patroni.** | Stop `patroni-self-heal.timer` and `cluster-health.timer` before maintenance that stops Patroni. |
| **Stopping etcd stops the local Patroni and PostgreSQL.** | `Requires=etcd.service`; do etcd work on a replica first. |
| **Patroni removes pgBackRest's recovery target.** | A point-in-time recovery runs under `pg_ctl` first, then Patroni takes the data directory. |
| **pgpool reads its TLS certificate at start.** | A reload keeps the old certificate; restart pgpool node by node. |
| **Passwords live in two places.** | PostgreSQL and `pool_passwd` on every pgpool node; the `postgres` role and application roles need both changed. Role passwords set at bootstrap are not changed by re-running a playbook. |
| **After a database re-bootstrap**, pgBackRest stops with `do not match the database`. | Run `stanza-upgrade` once on the backup node ([Troubleshooting](troubleshooting/troubleshooting.md)). |
| **The pgBackRest repository is a single copy** on the backup node unless you configure `repo2` (S3). | Losing that node loses the backups. |
| **`dnf` can hang for many minutes on a slow mirror.** | The playbooks set no download timeout. |

## 3. Not run on a cluster

The playbooks and the documentation cover these, but they have not been exercised end to end.

**Platforms and versions**
- Debian and Ubuntu, RHEL proper, other CentOS, Alma or Rocky minors.
- PostgreSQL 14, 15, 17 and 19 (16 and 18 were run), and pgpool-II other than 4.7.3.
- Mixed PostgreSQL versions across the lab comparison tables.
- A dedicated etcd witness group.

**Features**
- `pgpool_encrypt_passwords: true` (AES-encrypted `pool_passwd`).
- The PMM playbook.
- A deployment that follows [Manual](deployment/manual.md) by hand from start to finish.
- Power-off tests on the re-bootstrapped lab cluster (they were run on the first deployment).

**TLS**
- Client certificate verification (`verify-full`) and TLS 1.2-only clients.
- Rotation of the CA and of the etcd certificates (the Patroni / PostgreSQL / pgpool certificate rotation was run).
- TLS between pgpool watchdog nodes and on PCP.
- etcd and Patroni REST TLS under failure.

**Runbook procedures composed from tested steps, not run as written**
- A package (minor version) update with `dnf upgrade`.
- `patronictl pause` / `resume`.
- Replacing a node with a fresh OS through the playbooks.
- Restoring etcd after losing quorum (snapshot restore).
- Rotating the pgpool users written by playbook 04 and the PCP password.
- A procedure for two VIP holders that persist after the network heals (the case did not persist in the lab).

**Failure shapes**
- Failure of the pgpool integration itself: a missed or repeated `on_role_change` callback, an unreachable pgpool node during a callback, inconsistent PCP backend states. The reattach timer is the designed safety net; these were not injected separately (a primary detached in pgpool, and a powered-off VIP holder, were run).
- Asymmetric or one-way loss, packet loss and added latency beyond the single-standby test, partitioning a client from the VIP, 2-2 and 1-1-1 splits, a partition during a switchover or a backup.
- Failover under heavy concurrent write load (the canary is a single sequential writer; the 70-minute soak ran 100 tps alongside it).
- A loaded primary losing power under asynchronous replication (lost commits could be above 0; with quorum sync, none were lost).
- Human reaction time (the comparison with the manual-failover design uses a simulated 45 s).

**Scale and duration**
- Soaks longer than 70 minutes, autovacuum and bloat at scale, log rotation, disk-full behaviour, certificate expiry, and backups during the soak.
- Large databases: rebuild and base-backup times were measured on about 170 - 215 MB.
- Cost, licensing, vendor support.

## 4. How far the numbers carry

- The labs ran on one workstation with one virtual network: no cross-site latency or switch behaviour.
- Most results are single runs or a few runs; differences of a few seconds or a few percent are inside the noise.
- The first comparison table in [Choosing a Design](concepts/choosing-a-design.md) mixes PostgreSQL versions and replication modes; use the second table for like-for-like numbers.
- The first lab's "0 lost acknowledged commits" is a functional failover result: its replication mode was not recorded. The second lab, with quorum sync stated, is the durability evidence. See [Validation status](evidence/validation-status.md).
- The first lab's pgpool numbers were measured with `connect_timeout = 10`; the power-off write gap with 1000 was 25.4 s (before: 26 - 28 s).
- This repository's behaviour under the manual-failover design's tuned pgpool timeouts, and that design's under this one, was not measured.
- Memory per backend (10 MB assumed by the calculator) is an estimate; the first lab measured 12 - 14 MB average resident memory (shared pages included).
