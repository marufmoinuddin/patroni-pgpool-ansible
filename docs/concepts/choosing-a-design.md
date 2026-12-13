# Choosing a Design: Patroni (this repo) or Pgpool with a human in the loop

Two sibling repositories build a three-node PostgreSQL cluster behind pgpool-II on the same kind of VM
(4 vCPU, 4 GB, CentOS Stream 9) and were exercised with the same method:

* **A: this repo.** Patroni + etcd decide who is primary and fail over automatically; pgpool-II is only the
  pooler/VIP; pgBackRest for backups. PostgreSQL 16 (Percona), `synchronous_mode: quorum`.
* **B: `pgpool-ansible`.** PostgreSQL 17 (PGDG) + pgpool-II with watchdog/VIP. **Nothing promotes a standby**:
  an operator runs playbook 11. Asynchronous replication. No backup tooling.

Sources: A = [lab run 1](../evidence/lab-1-design-a.md) and [Resilience](resilience.md) "Measured on a Cluster";
B = [lab run 1](../evidence/lab-1-design-b.md).
Both were measured once or a few times on one workstation; differences of a few seconds are inside the noise.
Where the two are not comparable, the row says so.

## Comparison

| | A: Patroni + etcd + pgpool pooler + pgBackRest | B: PostgreSQL + pgpool watchdog, manual failover |
|---|---|---|
| Failover | automatic (Patroni, etcd lease) | **operator** runs playbook 11 (40 s); nothing is promoted by itself |
| Write gap, planned switchover | 3.4-4.2 s | 5.5 s (playbook 43 s) |
| Write gap, `kill -9` primary postgres | 5.8 s (Patroni restarts it) | 7.5 s (systemd restarts it; Pgpool never noticed) |
| Write gap, primary VM powered off | 26-28 s, automatic | 68 s *in the lab, of which 45 s was a simulated operator*; unbounded in practice (a person must act) |
| Write gap, VIP holder powered off | 22-29 s | 52 s (38 s with a tuned, non-default Pgpool profile) |
| Standby powered off | 2.5 s (quorum; 26 s with `synchronous_mode: true`) | writes and reads stall ~32 s (reads 58 s). With the tuned, non-default Pgpool profile writes were unaffected and reads stalled 13 s |
| Lost acknowledged commits | 0 (6139 acknowledged; quorum sync) | 0 in every run, but async and the lab primary was idle: a loaded primary losing power can lose commits (not measured) |
| Old primary comes back | rejoins as a replica by itself; 0 split-brain samples; softdog fencing | **starts as a second writable primary** (125 split-brain probe samples in ~2 min, until rebuilt). Pgpool keeps it out of the VIP path; direct connections can write. Playbook 12 `basebackup` 40 s; no `pg_rewind` path |
| Split-brain handling | DCS lease + watchdog fencing | none in software: "you are the fencing mechanism" (power it off, or disable its unit) |
| Read scaling, `pgbench -S` 16 clients | 12.9k tps, 1.23 ms (reads spread 32/24/43 %) | **15.3k tps, 1.03 ms** (30/36/34 %); PG17 vs PG16 matters here |
| Write tps, 16 clients scale 10 | ~570 tps, 28 ms (quorum sync) | 865 tps, 18.5 ms (async, PG17): **not like for like**, durability differs |
| Deploy | clean slate 1532 s (slow mirror), idempotent | clean slate 422 s (fast mirror; durations are not comparable), idempotent (`changed=0`); 8 defects found and fixed in the lab |
| Components per node | PostgreSQL, Patroni, etcd, pgpool, pgBackRest agent, softdog | PostgreSQL, pgpool |
| Idle memory (PSS) beyond postgres | pgpool 148-195 MB + Patroni 35 MB + etcd 76-83 MB | pgpool 143-151 MB |
| Backup | pgBackRest, archiving, restore test (included) | **none**; `archive_mode` is off and no variable enables it, the docs say "use pgBackRest or your own tooling" |
| Planned operations | `patronictl switchover`, `reinit`, playbook 08 (resize) | playbooks 11 (switchover), 12 (rebuild), 10 (resize; rolling restart under write load: 1.3 s gap, 0 failed writes) |
| Manual steps, primary VM lost and returned | 0 | decide, fence, 11, then 12 (+05): three playbook runs and the human's reaction time |
| Manual steps, standby or VIP node lost and returned | 0 | playbook 13 attach (21 s) after it is back |
| What the pager person needs at 3 a.m. | `patronictl list`, etcd health (quorum loss makes the cluster read-only), pgBackRest | someone *awake, authorised and with the control host* who can read `pcp_node_info`, decide and run a playbook; knowing never to power the old primary back on unfenced |
| Known gaps | Debian, PG 14/15/17, etcd witness not run; defects found in the labs were fixed (the second lab added three TLS ones) | Debian VMs, PG 16, TLS verification/rotation, loaded-primary loss not run; the second lab added TLS and fixed sync replication |
| PostgreSQL version used | Percona PG 16.16 | PGDG PG 17.12 |

## Choose A when

* **You need the cluster to heal without a person**: no one can be paged and answer within minutes, or an RTO
  near 30 s is a requirement. B's outage lasts until someone acts, and the lab's 68 s assumed a human reacting in 45 s.
* **You need near-zero data loss**: A runs quorum sync and was measured at 0 lost commits through crashes and
  three power-offs; B's synchronous mode (`pg_sync_replication`) only worked after a fix found in the second lab and, when the primary is cut off, blocks writes until an operator acts (measured: no write for 218 s).
* **A returning node must be safe by default**: A fenced and rejoined the old primary on its own, B did not.
* **You want backups and PITR in the same package** (pgBackRest, archive check, restore test) or TLS (playbook 09).
* **Your team can run etcd and Patroni** (quorum, `patronictl`, the "etcd quorum loss = read-only" finding) and accepts
  about 110 MB more memory per node and a DCS as a dependency.

## Choose B when

* **Policy or regulation wants a human to approve every promotion**, or you distrust automatic failover after
  false alarms (no promotion on a network blip, ever; no DCS to lose quorum).
* **Your team knows plain PostgreSQL and pgpool** and prefers two components per node and an Ansible runbook over
  Patroni and etcd; you want PostgreSQL 17 from PGDG.
* **A short outage is acceptable** and someone is reliably on call, or the workload is mostly reads (Pgpool keeps serving
  reads from the standbys while writes wait; reads stalled up to 58 s when a standby died in the default settings).
* **You already have a backup system** and can add your own fencing (for example, never auto-start PostgreSQL on a node
  that was powered off: `systemctl disable` it, or block 5432).
* **You want the faster read path and lower footprint** and can accept B's lower safety net. B won the `-S` row and the
  idle-memory row plainly.

## Second lab: PostgreSQL 18, TLS, partitions, watchdog split, soak (same replication mode on both)

The first table compared B's asynchronous replication with A's quorum sync; that was not like for like. The second lab
([evidence](../evidence/lab-2-comparison.md)) used **PostgreSQL 18.7 on both, TLS required on every client
connection, and the same replication mode on both** (synchronous: A quorum, B `ANY 1`; asynchronous only where stated).

| | A | B |
|---|---|---|
| Read-write pgbench, 16 clients, **synchronous** | 507 tps, 31.5 ms | 528 tps, 30.3 ms |
| Read-write pgbench, **asynchronous** | **822 tps**, 19.5 ms | 757 tps, 21.1 ms |
| Select-only pgbench, TLS, 16 clients | 10 066 tps, 1.59 ms | **12 272 tps**, 1.30 ms |
| Primary cut off from its peers for 120 s (partition) | **22 s** gap, 0 lost, 0 split-brain; isolated leader reset by its watchdog and rejoined | writes unavailable from the cut to the end of the run (218 s), including 90 s after the heal, until an operator attaches or promotes; 0 lost, 0 split-brain |
| VIP-holding Pgpool node cut off (watchdog split) | 30.5 s gap; **both nodes held the VIP at the +20 s sample**, one after +60 s (a repeat on A, see [Resilience](resilience.md), saw one holder at every 3 s sample) | 61 s gap; one VIP holder at every sample |
| 70-minute soak (canary 5/s + 100 tps TPC-B), both clusters at once | 15 499 acked, 0 failed, 0 lost, 0 split-brain, no memory growth | 15 524 acked, 0 failed, 0 lost, 0 split-brain, no memory growth |
| Client connections held on the servers during the soak | 82-84 | 33 |

Single runs. Differences of a few percent are noise; the solid findings are: synchronous replication costs each design
about a third of its write throughput; a partitioned primary is handled in 22 s by A and not at all by B without an
operator; B reads were faster and used fewer server connections.

Defects this lab found in **this repo** and fixed (uncommitted at the time of writing): `pg_ssl: true` could not bootstrap
(no `ssl_cert_file/key_file/ca_file`), Pgpool kept `ssl = off` behind `hostssl` rules, and playbook 04 discovered the Patroni
leader over plain `http` with `patroni_restapi_tls: true`. TLS to PostgreSQL and Pgpool was verified on TLSv1.3 on this
repo's cluster; `verify-full`, certificate rotation and etcd/Patroni REST TLS under failure were not tested.
In B the lab found that `pg_sync_replication: true` had never taken effect (an invalid `synchronous_standby_names` for
host names with a hyphen), and that TLS had not been implemented; both are fixed there.

## What we did not measure

* Debian/Ubuntu on VMs for either design; PostgreSQL 16/17 in the second lab; the first table mixes versions and replication modes,
  so use the second table for comparisons.
* TLS certificate verification, rotation and expiry; asymmetric partitions, packet loss, a split other than one node cut off from its
  two peers; any soak longer than 70 minutes.
* A *loaded* primary losing power under B's asynchronous replication (the lost-commit count could be above 0).
* Human reaction time; B's numbers use a simulated 45 s.
* A's behaviour under B's tuned timeouts, and B's under A's. (A's `connect_timeout` was 10, which pgpool reads in milliseconds; a later
  lab test showed that it marked a healthy standby with 30 ms of added latency down, so A now uses 1000. The numbers above were measured
  with the old value.)
* Large databases: rebuild and base-backup times were measured on about 170 MB.
* Anything about cost, licensing, vendor support or monitoring.
