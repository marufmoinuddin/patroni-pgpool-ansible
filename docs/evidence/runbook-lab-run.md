# Lab evidence: the operator runbooks

> What was run to write [Runbooks](../operations/runbooks.md), and what came out. Raw logs are not published.

**Environment.** Three CentOS Stream 9 VMs (4 vCPU, 4 GB) with Percona PostgreSQL 18.7, Patroni, etcd 3.5 and pgpool-II 4.7, TLS on for etcd, the Patroni REST API, PostgreSQL and pgpool, `synchronous_mode: quorum`; a fourth VM held the pgBackRest repository. The database held about 215 MB, so copy and replay times are for a small database. One run of each procedure, not a statistical sample.

| Procedure | Result |
|---|---|
| Reinitialise a running replica (`patronictl reinit`) | `streaming` again after 12 s |
| Rebuild a replica whose data directory was deleted (Patroni stopped, then started) | `streaming` after 6 s |
| Replace an etcd member (stop, wipe, `member remove`, `member add`, start as `existing`) | 3 of 3 healthy 11 s after the stop; Patroni stopped with etcd and was back about 15 s after etcd, then streaming |
| Rolling restart of all three nodes for a pending parameter, five writes per second through the VIP | 308 acknowledged, 27 failed attempts, longest gap 6.9 s; no pending restart afterwards |
| Rotate the `replicator` password (ALTER ROLE, edit `patroni.yml` on all nodes, `patronictl reload`) | no restart; after the walsenders were terminated both standbys reconnected and streamed |
| Rotate the `postgres` password | worked after the same steps; a switchover then ran normally; logins through the VIP failed (`username "postgres" or password does not exist in backend`) until the `pool_passwd` entry was updated on each pgpool node and reloaded |
| Rotate an application role | old password refused and new accepted through the VIP after the `pool_passwd` update and `pcp_reload_config`; neither worked between the two steps |
| Rotate the Patroni/PostgreSQL/pgpool certificate (delete, playbook 09, `patronictl reload`) | Patroni and PostgreSQL served the new certificate within 8 s; pgpool kept the old one after `pcp_reload_config` and served the new one after a restart |
| Rolling pgpool restart, VIP holder last, a probe every 0.5 s through the VIP | 3 failed of 109, all at the restart of the VIP holder |
| Scratch point-in-time restore on a replica | five rows written after the target absent, ten before it present; `pg_ctl -w` did not return, polling with `psql` did |
| Full-cluster point-in-time restore, Patroni started on the restored directory | the recovery target was ignored: Patroni removed it and all WAL was replayed (the five later rows were present) |
| Same, with the self-heal timers running | the timer restarted Patroni on a node holding old data; it became Leader on a new timeline |
| Full-cluster point-in-time restore, timers stopped, recovery with `pg_ctl` first | `pgbackrest restore` 6 s, promotion at the target after about 6 s of replay, Patroni then took the directory as Leader; two nodes rebuilt by basebackup; under two minutes in all; the later rows were gone; pgpool recovered by itself; `pgbackrest check` and a full backup (16 s) passed |
| `pgbackrest-restore-test.service` started by hand | 15 s on a replica (restore, start, `SELECT 1`), 10 s on the backup node (`verify`) |
| Re-run `03_Configure_Patroni.yml` on the live cluster to change the replication password | refused by design (an existing install is detected); nothing changed |

**Not run:** a package upgrade (no newer minor version was available), `patronictl pause`, replacing a node with a fresh OS through the playbooks, loss of etcd quorum, CA or etcd certificate rotation, the pgpool users written by playbook 04, `pgpool_encrypt_passwords`.

**Findings that changed the documentation.**
1. Playbook 03 cannot apply a change to a live cluster; the docs said to re-run it. Corrected in the operations guide, quick start and architecture page.
2. The self-heal timer restarts a Patroni stopped by hand within the member TTL.
3. Patroni erases pgBackRest's `recovery_target_*` on start.
4. pgpool needs a restart, not a reload, to serve a new certificate.
5. Changing the `postgres` or an application password also needs the `pool_passwd` entry changed on every pgpool node.
6. The restore example in the operations guide ran `restore` on the backup node, which has no PostgreSQL; `restore` runs on the DB node that receives the data.
7. (From reading the playbook; not run.) Playbook 02 renders `--initial-cluster-state new` for a member whose data directory was wiped, so it cannot add a replacement member to an existing cluster; the member must be added by hand. Open: the playbook has no way to say "join an existing cluster".
