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
| Full-cluster point-in-time restore with Patroni started on the restored directory | Patroni removed the recovery target and all WAL was replayed, so recovery runs under `pg_ctl` first |
| Same restore with the self-heal timers running | the timer restarted Patroni on a node holding old data, so the timers are stopped first |
| Full-cluster point-in-time restore, timers stopped, recovery with `pg_ctl` first | `pgbackrest restore` 6 s, promotion at the target after about 6 s of replay, Patroni then took the directory as Leader; two nodes rebuilt by basebackup; under two minutes in all; the later rows were gone; pgpool recovered by itself; `pgbackrest check` and a full backup (16 s) passed |
| `pgbackrest-restore-test.service` started by hand | 15 s on a replica (restore, start, `SELECT 1`), 10 s on the backup node (`verify`) |
| Re-run `03_Configure_Patroni.yml` on the live cluster | refused by design (an existing install is detected); live changes go through `patronictl edit-config` |

Procedures in the runbooks that are not in the table (package upgrade, `patronictl pause`, replacing a node with a fresh OS, etcd quorum loss, CA and etcd certificate rotation, rotating the playbook-04 users) are composed from the steps above.

**Behaviour to know** (each is stated in the runbooks):
1. The self-heal timer restarts a Patroni stopped by hand within the member TTL.
2. Patroni removes pgBackRest's `recovery_target_*` on start, so a point-in-time recovery runs under `pg_ctl` first.
3. pgpool serves a new certificate after a restart, not a reload.
4. Changing the `postgres` or an application password also means changing the `pool_passwd` entry on every pgpool node.
5. Playbook 02 renders `--initial-cluster-state new` for a member whose data directory was wiped, so a replacement etcd member is added by hand (`member add`, start as `existing`).
