# Runbooks — Day-to-Day Procedures

> **Scope:** Step-by-step procedures for the jobs an operator actually does: routine checks, maintenance, rebuilding nodes, restoring data, rotating secrets. For one-line commands see [Daily Commands](operations.md); for symptoms see [Troubleshooting](../troubleshooting/troubleshooting.md).

## How these were verified

Every procedure marked **Tested** was run on the lab cluster: three CentOS Stream 9 VMs (4 vCPU, 4 GB) running Percona PostgreSQL 18.7 with Patroni, etcd and pgpool-II, TLS on, plus a pgBackRest node. The database held about 215 MB, so the times below are for a small database; copy and replay times grow with size. Anything not run is marked **Not tested** and says which parts were. The table of what was run is in [the lab evidence](../evidence/runbook-lab-run.md).

Commands assume the repository defaults: Patroni scope `pgcluster`, config `/etc/patroni/patroni.yml`, data directory `/var/lib/pgsql/<ver>/data/<scope>`, backup stanza equal to the scope. Adjust to your `variables.yaml`.

```bash
# Used throughout (run as root on a DB node)
pc() { patronictl -c /etc/patroni/patroni.yml "$@"; }
# etcd with TLS (the default when etcd_tls is on). Without TLS, use http:// and drop the three cert flags.
ectl() { ETCDCTL_API=3 etcdctl --endpoints=https://$(hostname -i):2379 \
           --cacert=/etc/etcd/tls/ca.crt --cert=/etc/etcd/tls/client.crt --key=/etc/etcd/tls/client.key "$@"; }
# pgpool control channel (PCP user, not a PostgreSQL role)
pcp() { sudo -u postgres env PCPPASSFILE=/etc/pgpool-II/.pcppass "$@" -h localhost -p 9898 -U pgpool_pcp -w; }
```

## Six things that are not obvious

These were found by running the procedures, and each one changes what you should do.

1. **Playbook 03 refuses to run on a node that already has Patroni.** It is a bootstrap playbook. Day-2 changes go through `patronictl edit-config` (cluster-wide settings) or by editing `/etc/patroni/patroni.yml` (node-local settings). Re-running 00/03 does not apply a change to a live cluster.
2. **The self-heal timer restarts a Patroni you stopped by hand.** A stopped member stays in the DCS as `stopped` for up to the TTL (20 s), and `patroni-self-heal.timer` restarts the local Patroni when it sees that. Stop `patroni-self-heal.timer` and `cluster-health.timer` before any maintenance that stops Patroni, and start them again afterwards. (In the lab this brought a half-restored cluster back up on old data and ruined a restore attempt.)
3. **Stopping etcd stops the local Patroni and PostgreSQL** (`Requires=etcd.service`). Do etcd work on a replica, never first on the leader.
4. **Patroni erases `recovery_target_*`.** If you restore with pgBackRest and then start Patroni, Patroni rewrites the recovery settings and the node replays all WAL to the end, ignoring your target. Recover with plain `pg_ctl` first, then hand the finished data directory to Patroni (runbook 9).
5. **pgpool does not re-read its TLS certificate on reload.** A new certificate needs a restart of pgpool (runbook 11). Patroni and PostgreSQL pick it up with `patronictl reload`.
6. **A client password lives in two places.** PostgreSQL holds the verifier; every pgpool node holds a copy in `pool_passwd`. Rotating the `postgres` role or an application role means updating both (runbooks 10c, 10d).

---

## 1. Routine checks

**Daily** (about two minutes, or let monitoring do it):

```bash
pc list                                        # one Leader, the rest "Quorum Standby ... streaming", same TL, Lag 0
ectl endpoint health --cluster                 # 3 of 3 true
pcp pcp_watchdog_info                          # one LEADER, others STANDBY, quorum "YES"
pcp pcp_node_info 0; pcp pcp_node_info 1; pcp pcp_node_info 2   # all "up"
systemctl --failed                             # nothing (run on every node, including the backup node)
tail -n 3 /var/log/patroni/cluster_health.log  # "RESULT OK"
sudo -u postgres psql -Atc "select application_name, state, sync_state from pg_stat_replication"
sudo -u postgres psql -Atc "select archived_count, failed_count, last_failed_time from pg_stat_archiver"   # failed_count 0 and not growing
# on the backup node:
sudo -iu postgres pgbackrest --stanza=pgcluster info    # status ok, newest backup under a day old
```

What "healthy" looks like in the monitor log: `leader=db1 leader_writable=1 etcd=3/3 wd_quorum=1 backends=3/3 vip=1 members=3 nonrunning=0 lag_sec=0`. `vip=1` appears on one node only.

**Weekly:** confirm the restore test passed (`systemctl status pgbackrest-restore-test.service` on a replica and on the backup node), check disk (`df -h` on the data, WAL and backup volumes), and read the config-drift report (`systemctl status pg-config-drift.service`).

**Monthly:** rehearse a planned switchover (runbook 3) and one rolling restart (runbook 4). A procedure you only read about will not work the first time.

**Alert on:** `sum(vip_present) > 1` or `== 0` for a minute, `failed_count` of `pg_stat_archiver` growing, a backup older than 36 hours, any failed systemd unit, WAL volume above 70 %.

---

## 2. Before maintenance that stops Patroni or etcd

**Tested.**

```bash
# on every DB node
systemctl stop patroni-self-heal.timer cluster-health.timer
# ... maintenance ...
systemctl start patroni-self-heal.timer cluster-health.timer
```

`pc pause` / `pc resume` stop automatic failover while Patroni keeps running (for example while you work on the network). **Not tested here.**

---

## 3. Planned switchover

**Tested.** Zero data loss; clients see a short pause.

```bash
pc list                                         # note the Leader and that every standby streams with Lag 0
pc switchover pgcluster --leader <current-leader> --candidate <new-leader> --force
pc list                                         # new Leader, TL increased by one, old leader is a standby
```

Measured under five writes per second through the VIP: about 3.5 s of failed attempts (16 of 230), no acknowledged write lost. Patroni tells pgpool who leads through the `on_role_change` callback; `auto_failback` and the 5 s `pgpool-reattach.timer` re-attach the old leader. Do not detach nodes in pgpool by hand.

---

## 4. Rolling restart: applying a setting that needs a restart

**Tested.** Used for any PostgreSQL parameter marked "restart required" and for OS or kernel work that needs a reboot (reboot instead of `restart` in step 3).

```bash
# 1. change the setting in the DCS (cluster-wide)
pc edit-config --set postgresql.parameters.max_connections=200 --force
pc list        # the "Pending restart" column shows * and the reason on every node

# 2. restart the replicas, one at a time, waiting for "streaming" in between
pc restart pgcluster <replica-1> --pending --force
pc restart pgcluster <replica-2> --pending --force

# 3. move the leader role away, then restart the old leader (now a replica)
pc switchover pgcluster --leader <leader> --candidate <replica-1> --force
pc restart pgcluster <old-leader> --pending --force

pc list        # no pending restart, all streaming
```

Measured under five writes per second through the VIP, the whole procedure across all three nodes: 308 writes acknowledged, 27 attempts failed, longest gap between acknowledged writes 6.9 s (the switchover plus pgpool re-searching for the primary). The cost of a replica restart alone was not measured separately.

Settings that do not need a restart are applied by `edit-config` alone and reach every node in a few seconds. Settings that only apply to one node (`patroni.yml` itself) are edited on that node and applied with `pc reload pgcluster <member>`.

If you changed the hardware, re-run `00_Autotune.yml` and then `08_Apply_Sizing.yml` to see what the calculator would now set (it only reports); apply the differences with `edit-config` as above.

## 5. Minor version update (PostgreSQL, Patroni, pgpool, etcd packages)

**Not tested end to end:** the lab had no newer minor version to install. It is the rolling restart of runbook 4 with the package upgrade added, and both halves were run.

Per node, replicas first, leader last (after a switchover):

```bash
systemctl stop patroni-self-heal.timer cluster-health.timer       # runbook 2
dnf upgrade 'percona-postgresql18*' 'percona-patroni*'            # exact package names: rpm -qa | grep -i -E 'percona|patroni|pgpool|etcd'
systemctl restart patroni          # replica: Patroni restarts PostgreSQL; wait for "streaming" in pc list
systemctl start patroni-self-heal.timer cluster-health.timer
```

For pgpool, restart one node at a time, the node holding the VIP last (see runbook 11 for the measured effect: about 5 s on the VIP). For etcd, restart one member at a time and wait for `ectl endpoint health --cluster` to show three healthy before the next. A **major** version upgrade is not covered by these playbooks.

---

## 6. Rebuild a replica whose data is lost, corrupt, or too far behind

**Tested.** Patroni copies the data from the leader with `pg_basebackup`.

Data directory still there, node still running:

```bash
pc reinit pgcluster <member> --force      # 12 s for 215 MB, back to "streaming"
```

Data directory gone (disk replaced, wiped by mistake) with Patroni stopped:

```bash
systemctl stop patroni                    # if running
# recreate nothing: Patroni builds the data directory itself
systemctl start patroni                   # back to "streaming" in 6 s for 215 MB
```

Then `pc list` and, in pgpool, `show pool_nodes` through the VIP: the node should return to `up` on its own. The time grows with database size; a 1 TB copy takes as long as the network and disk allow, and it loads the leader.

---

## 7. Replace an etcd member

**Tested** on a live three-node cluster (replica node, data directory wiped).

Do this on a **replica** node first. Stopping etcd stops Patroni and PostgreSQL on that node (runbook 2 and point 3 above); on the leader that would trigger a failover.

```bash
# on the node being rebuilt (db1 here)
systemctl stop patroni-self-heal.timer cluster-health.timer
systemctl stop etcd                       # Patroni and PostgreSQL stop with it
rm -rf /var/lib/etcd/member

# on a healthy node
ectl member list -w table                 # note the ID of the dead member
ectl member remove <old-id>
ectl member add db1 --peer-urls=https://<db1-ip>:2380

# on the rebuilt node: it must join as "existing", not "new"
sed -i 's/--initial-cluster-state new/--initial-cluster-state existing/' /etc/systemd/system/etcd.service
systemctl daemon-reload && systemctl start etcd
systemctl start patroni                   # it came back by itself about 15 s after etcd in the lab run, with the timers running
systemctl start patroni-self-heal.timer cluster-health.timer

ectl endpoint health --cluster -w table   # 3 of 3 true; about 11 s from stop to healthy
pc list                                   # the node returns to "streaming"
```

**Do not run `02_Configure_Etcd.yml` for a member whose data directory you just wiped:** the playbook picks `new` when `/var/lib/etcd/member` is missing, and a `new` member cannot join an existing cluster. After the member has joined, re-running 02 is safe (it sees the data and renders `existing`).

If a member is lost and **quorum is lost** (two of three gone), this procedure does not apply; restore etcd from a snapshot (`etcdctl snapshot restore`) on the surviving node, or rebuild the cluster from a pgBackRest backup (runbook 9). That case was not tested.

---

## 8. Replace a failed node completely (new VM or reinstalled OS)

**Not tested end to end.** The pieces that were tested on an in-place rebuild: the etcd member replacement (runbook 7) and the replica rebuild from the leader (runbook 6). What was not run: provisioning a fresh OS and the playbooks against it.

Outline:

1. If the dead node was the leader, check that Patroni already failed over (`pc list`) and that writes work through the VIP.
2. Remove the dead etcd member and add the new one (runbook 7, first and second block).
3. Install the OS and packages with `01_Install_Percona.yml --limit <new>`; keep the same hostname and IP so that `variables.yaml`, `/etc/hosts`, the firewall rules and pgpool's backend list stay valid.
4. Start etcd on the new node with `--initial-cluster-state existing` (runbook 7, third block).
5. Run `03_Configure_Patroni.yml --limit <new>`. Its guard looks at the host it runs on, and the new node has no `patroni.yml`, so it proceeds. Patroni then builds the data directory from the leader. Then `04`, `05` (the backup node needs the new host's SSH key) and `06` with the same `--limit`.
6. Confirm with the daily checks (runbook 1).

Changing a node's name or IP is a larger change (pgpool backends, etcd peer URLs, `pg_hba`, the pgBackRest configuration on the backup node) and is not covered.

---

## 9. Restore from backup

All three parts below are **Tested**. pgBackRest runs `restore` on the machine that receives the data, which is a DB node (the backup node has no PostgreSQL). The repository is read over SSH from the backup node.

### 9a. Prove the backups restore (what the weekly timer does)

```bash
systemctl start pgbackrest-restore-test.service      # on a replica: restores the latest backup to /var/tmp, starts it, runs SELECT 1, deletes it (15 s here)
systemctl start pgbackrest-restore-test.service      # on the backup node: pgbackrest verify of the whole repository (10 s)
```

### 9b. Look at the data as it was at a point in time, without touching the cluster

Use this to see what a table looked like before a bad change, or to copy rows back. Run it on a **replica** with enough free space for a second copy of the database.

```bash
sudo -u postgres bash
D=/var/tmp/pitr-scratch; mkdir -p $D && chmod 700 $D
pgbackrest --stanza=pgcluster --pg1-path=$D/pgdata --type=time \
  --target="2026-12-13 03:35:15.736867-05" --target-action=promote restore
/usr/pgsql-18/bin/pg_ctl -D $D/pgdata -o "-c listen_addresses='' -c unix_socket_directories=$D -c port=5499 -c archive_mode=off -c synchronous_standby_names='' -c hot_standby=off -c shared_buffers=128MB -c huge_pages=off" start
psql -h $D -p 5499 -d postgres      # wait until pg_is_in_recovery() is false, then query
/usr/pgsql-18/bin/pg_ctl -D $D/pgdata -m fast stop; rm -rf $D
```

The target needs a **time zone offset** and must be a moment for which WAL is archived (check `pgbackrest info` for the WAL range). In the lab test the five rows inserted after the target were absent and the ten rows before it were present. Do not use `pg_ctl -w` here: it did not return on the first attempt, so poll with `psql` instead.

### 9c. Restore the whole cluster to a point in time (or after losing every DB node)

This replaces the cluster's data. Every row written after the target is lost. Decide the target first, tell the application owners, and stop the application (or pgpool, `systemctl stop pgpool` on each node) so that nothing writes mid-way.

```bash
# 1. on every DB node: stop the helpers, then Patroni (replicas first, leader last)
systemctl stop patroni-self-heal.timer cluster-health.timer
systemctl stop patroni

# 2. on one node (the "restore node"): drop the cluster's state from the DCS
printf 'pgcluster\nYes I am aware\n' | pc remove pgcluster

# 3. on the restore node: replace its data directory with the restored copy
D=/var/lib/pgsql/18/data/pgcluster
rm -rf $D
sudo -u postgres pgbackrest --stanza=pgcluster --type=time \
  --target="2026-12-13 03:35:15.736867-05" --target-action=promote restore        # 6 s for 215 MB
# (no --type: restores to the end of the archive; --type=immediate: only to the end of the backup)

# 4. recover WITHOUT Patroni, so that the target is honoured (point 4 above)
sudo -u postgres /usr/pgsql-18/bin/pg_ctl -D $D \
  -o "-c archive_mode=off -c synchronous_standby_names=''" start
until [ "$(sudo -u postgres psql -X -Atc 'select pg_is_in_recovery()')" = f ]; do sleep 3; done   # promoted at the target
sudo -u postgres psql -Atc "select ..."          # check the data is what you expect
sudo -u postgres /usr/pgsql-18/bin/pg_ctl -D $D -m fast stop

# 5. start Patroni on the restore node: it finds data and no cluster in the DCS and becomes the Leader on a new timeline
systemctl start patroni

# 6. on every other node: delete the old data directory and start Patroni (it copies from the new leader)
rm -rf $D && systemctl start patroni

# 7. start the helpers again, take a fresh full backup, and check the archive
systemctl start patroni-self-heal.timer cluster-health.timer       # on every DB node
sudo -iu postgres pgbackrest --stanza=pgcluster --type=full backup # on the backup node (16 s)
sudo -iu postgres pgbackrest --stanza=pgcluster check
```

Measured on the lab: under two minutes from stopping the last Patroni to three streaming nodes. The test table held 10 rows before the target and 5 after it; after the restore the 10 were there and the 5 were gone. pgpool needed nothing: the three backends returned to `up` by themselves.

Two earlier attempts went wrong and explain steps 1 and 4. In the first, Patroni was started on the restored data directory directly, rewrote the recovery settings and replayed everything (the 5 rows survived). In the second, the self-heal timer restarted Patroni on a node with old data, which became Leader on a new timeline and pulled the restored node along as its standby.

A normal Patroni restart or failover does not need any of this; this is for lost data or a bad change. If a restore of the **latest** state is enough and a node is simply broken, use runbook 6.

---

## 10. Rotate passwords

The PostgreSQL role passwords are set when the cluster is bootstrapped. Changing them in `variables.yaml` and re-running a playbook does **not** change a running cluster (03 refuses to run, 04 only sets the pgpool users). Rotate by hand; afterwards update `variables.yaml` so that a future rebuild uses the new values.

Read the new value into a shell variable instead of typing it on the command line:

```bash
read -rs NEW; export NEW        # type it, press Enter
```

### 10a. Replication password (`replicator`)  — Tested

```bash
# on the leader: change the role (it replicates to the standbys)
printf "ALTER ROLE replicator PASSWORD :'pw';\n" | sudo -u postgres psql -v ON_ERROR_STOP=1 -v pw="$NEW"

# on EVERY DB node: replace the password under postgresql.authentication.replication in patroni.yml, then reload
vi /etc/patroni/patroni.yml                    # postgresql: authentication: replication: password
pc reload pgcluster --force
```

No restart is needed. Patroni rewrites its password file and the standbys use the new password the next time they connect. Proof from the lab: after the reload, the walsenders on the leader were terminated; both standbys reconnected and returned to `streaming` with the new password. Do the `patroni.yml` edit on all nodes quickly: a standby that reconnects before its edit fails until it is edited and reloaded.

### 10b. Superuser password (`postgres`) — Tested, with 10c

Same as 10a with `ALTER ROLE postgres` and `postgresql.authentication.superuser.password`, then do 10c. After the lab rotation a switchover worked normally.

### 10c. The `postgres` entry in pgpool's `pool_passwd` — Tested

pgpool authenticates clients itself, so a role that logs in through the VIP needs its new password in `/etc/pgpool-II/pool_passwd` on **every** pgpool node. Until then logins through the VIP fail with `username "postgres" or password does not exist in backend` (direct connections to 5432 are unaffected).

```bash
# on every DB node
sed -i "s/^postgres:.*/postgres:$NEW/" /etc/pgpool-II/pool_passwd
pcp pcp_reload_config                         # reload, no restart
```

### 10d. An application role — Tested

```bash
# on the leader
printf "ALTER ROLE app PASSWORD :'pw';\n" | sudo -u postgres psql -v ON_ERROR_STOP=1 -v pw="$NEW"
# on every DB node (pgpool_app_users entries are the same format)
sed -i "s/^app:.*/app:$NEW/" /etc/pgpool-II/pool_passwd && pcp pcp_reload_config
```

There is a gap of a few seconds between the two steps in which neither the old nor the new password works through the VIP. Existing sessions are not cut. In the lab the new password worked after the reload and the old one was refused.

### 10e. Not covered

The pgpool users written by playbook 04 (`pgpool_admin`, the health-check user) and the PCP password (`pcp.conf`) are set by playbook 04, which is safe to re-run, but a rotation through it was not run. `pgpool_encrypt_passwords` (hashed values in `pool_passwd`) was not run either.

---

## 11. Rotate TLS certificates (leaf certificates)

**Tested** for the Patroni / PostgreSQL / pgpool certificate. One certificate per node, `/etc/patroni/tls/server.pem`, serves the Patroni REST API, PostgreSQL and pgpool. The etcd certificates and the CA were not rotated.

```bash
# on the control node, in the repository: remove the certificates to renew; the playbook re-issues what is missing and copies it to the nodes
cp -a tls tls.bak                      # keep the old ones; the directory holds private keys, keep it private
rm tls/patroni-db*.crt
ansible-playbook -i hosts playbooks/09_Generate_TLS.yml

# on any DB node: Patroni and PostgreSQL pick up the new certificate on a reload (about 8 s)
pc reload pgcluster --force

# pgpool needs a RESTART (a reload leaves the old certificate in use). One node at a time, the VIP holder last:
systemctl restart pgpool               # on db-a, wait 12 s; on db-b, wait 12 s; then on the node that holds the VIP
```

Check what each endpoint serves; the serial number must change on every node and every port:

```bash
for p in "8008" "5432 -starttls postgres" "9999 -starttls postgres"; do
  echo | openssl s_client -connect <node-ip>:$p 2>/dev/null | openssl x509 -noout -serial -enddate
done
```

Measured: Patroni and PostgreSQL showed the new certificate within 8 s of the reload, without a restart. Restarting pgpool on the two nodes without the VIP cost nothing; restarting the node that held the VIP gave about 5 s of failed connections through the VIP (3 of 106 probes at 0.5 s), after which the VIP was on another node. Clients that hold open connections through the restarted node are disconnected and must reconnect.

Certificates last `tls_cert_days` (825 by default); the sizing check (`08_Apply_Sizing.yml`) reports etcd certificate expiry. Put the renewal in the calendar at least a month before.

---

## 12. After a watchdog split (a pgpool node lost the others)

Seen in the lab by cutting the VIP-holding standby off the network for 100 s. **Tested.**

What you will see:

- Through the VIP: about 39 s with no answer, then service from another node. At every sample exactly one node held the VIP; a short double VIP is possible in principle (the monitoring alert in runbook 1 covers it) and was seen once in a different lab run.
- On the cut-off node: writes are refused with `cannot execute INSERT in a read-only transaction`. Its monitor logs `etcd quorum lost`, `no Patroni leader` and `pgpool watchdog quorum lost`. This is the intended fencing: the node that cannot reach etcd cannot take writes.
- On the other two nodes: normal service; no data differs (both showed 371 rows after the test).

What to do:

```bash
# 1. restore the network. Nothing needs restarting; the node rejoins by itself and its pgpool accepts writes again.
# 2. then confirm
pc list ; pcp pcp_watchdog_info ; ip -4 addr | grep <vip>        # one VIP holder, quorum YES, one Leader
```

If two nodes still hold the VIP after the network is healthy, check `pcp_watchdog_info` on both; that case did not persist in the lab, so a procedure for it was not tested.

---

## Further reading

- [Daily Commands](operations.md): one-liners by component
- [Resilience](../concepts/resilience.md): what the system does on its own and the measured numbers
- [Troubleshooting](../troubleshooting/troubleshooting.md): symptoms, causes, fixes
- [Security](security.md): secrets and exposure
