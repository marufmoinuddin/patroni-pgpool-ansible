# Operations Guide — Daily Commands

> **Scope:** The commands you will run every day against this cluster, grouped by component. For step-by-step procedures (maintenance, rebuilding nodes, restores, rotating secrets) see [Runbooks](runbooks.md).

---

## Patroni (run on any node)

```bash
# Cluster status — THE command you will use daily
patronictl -c /etc/patroni/patroni.yml list

# Details about one member
patronictl -c /etc/patroni/patroni.yml show-config

# Planned switchover (move primary to db2) — safe, zero downtime
patronictl -c /etc/patroni/patroni.yml switchover

# Restart a node's PostgreSQL (rolling, Patroni-aware)
patronictl -c /etc/patroni/patroni.yml restart pgcluster

# Failover NOW (promote a specific replica)
patronictl -c /etc/patroni/patroni.yml failover

# Pause automatic failover (maintenance window)
patronictl -c /etc/patroni/patroni.yml pause
# ... work on the cluster ...
patronictl -c /etc/patroni/patroni.yml resume

# History of leaders/timelines
patronictl -c /etc/patroni/patroni.yml history
```

## etcd

```bash
# With TLS (the default) add: --endpoints=https://<node>:2379 --cacert=/etc/etcd/tls/ca.crt --cert=/etc/etcd/tls/client.crt --key=/etc/etcd/tls/client.key
# Health of the quorum
ETCDCTL_API=3 etcdctl --endpoints=http://192.168.122.150:2379 endpoint health

# Member list
ETCDCTL_API=3 etcdctl --endpoints=http://192.168.122.150:2379 member list

# Inspect Patroni keys
ETCDCTL_API=3 etcdctl --endpoints=http://192.168.122.150:2379 \
  get /percona_lab/pgcluster --prefix

# Who is the current leader?
ETCDCTL_API=3 etcdctl --endpoints=http://192.168.122.150:2379 \
  get /percona_lab/pgcluster/leader
```

## pgpool-II

The `pcp_*` commands authenticate with the PCP user (`pcp_user`, default `pgpool_pcp`, not a PostgreSQL role) and read the password from `/etc/pgpool-II/.pcppass` (`/etc/pgpool2/.pcppass` on Debian), which only `postgres` can read. Run them as `sudo -u postgres env PCPPASSFILE=/etc/pgpool-II/.pcppass pcp_node_info -h localhost -p 9898 -U pgpool_pcp -w`; the shorter forms below assume that setup.

The quickest view of the backends goes through the VIP with an ordinary role: `psql -h <vip> -p 9999 -U <role> -d postgres -c 'show pool_nodes'` (all `up`, one `primary`, two `standby`). pgpool makes no failover decisions; after a failover Patroni tells it who leads, `auto_failback` re-attaches standbys within about 15 s, and `pgpool-reattach.timer` (every 5 s, log `/var/log/pgpool/reattach.log`) re-attaches a Leader that Patroni restarted in place. Do not detach nodes by hand during normal operation.

```bash
# Watchdog cluster status (who is leader, who owns the VIP)
pcp_watchdog_info -h localhost -p 9898 -U pgpool_pcp -w

# Node status (backend list)
pcp_node_info -h localhost -p 9898 -U pgpool_pcp -w

# Pool status per database
pcp_pool_status -h localhost -p 9898 -U pgpool_pcp -w

# Attach / detach a backend manually (node id is positional)
pcp_attach_node -h localhost -p 9898 -U pgpool_pcp -w 1
pcp_detach_node -h localhost -p 9898 -U pgpool_pcp -w 1

# pgpool logs
journalctl -u pgpool -f
```

Monitoring tip: every node writes `vip_present` (0 or 1) to the node_exporter textfile collector. Alert on `sum(vip_present) > 1` for more than a minute (a watchdog split can briefly give two nodes the VIP) and on `sum(vip_present) == 0` for more than a minute (no endpoint).

## Backups (pgBackRest — backup node)

```bash
# Backup info
sudo -iu postgres pgbackrest --stanza=pgcluster info

# Full backup
sudo -iu postgres pgbackrest --stanza=pgcluster --type=full backup

# Incremental backup
sudo -iu postgres pgbackrest --stanza=pgcluster --type=incr backup
```

`restore` runs on the **DB node that receives the data**, not on the backup node (which has no PostgreSQL). Do not start Patroni on a point-in-time restore: it erases the recovery target and replays everything. The tested procedures (check a backup, look at old data in a scratch copy, restore the whole cluster to a point in time) are in [Runbooks](runbooks.md), section 9.

## Monitoring (PMM) — optional, disabled by policy

PMM is **disabled by policy** in `site.yml` (play 07 is commented out). If you re-enable it:

- **Web UI:** `https://192.168.122.153:443` — PostgreSQL Overview, replication graphs, query analytics
- **CLI from any PG node:**
  ```bash
  pmm-admin list          # what's being monitored
  pmm-admin status        # agent health
  pmm-admin add postgresql   # add a PostgreSQL service
  ```

Without PMM, cluster health is still monitored by playbook 06's `cluster_health.sh` (see below).

## Health & Self-Healing (installed by playbook 06)

```bash
# Self-heal timer status
systemctl status patroni-self-heal.timer
systemctl status cluster-health.timer

# Health monitor log
tail -f /var/log/patroni/cluster_health.log

# Durable leader-event log (every election, read-only leader, etcd quorum loss)
tail -f /var/log/patroni/leader_events.log
```

## Routine

- **Rehearse monthly.** Do a planned switchover and a leader kill on a schedule; a cluster you never test is a false promise.
- **Lag budget.** `maximum_lag_on_failover` (1 MB by default) stops a far-behind replica from being promoted. Raise it to 100 MB–1 GB for busy workloads if you prefer availability over zero loss.
- **Back up etcd too.** It holds the cluster state under `/<patroni_namespace>/<patroni_scope>`. Check with `etcdctl get --keys-only --prefix /` and include `etcdctl snapshot save` in the backup plan.
- **Backups are scheduled by playbook 05** (full, differential and check timers) and verified weekly (`pgbackrest verify` on the backup node, a scratch restore on the DB nodes). Check `systemctl list-timers 'pgbackrest*'` and `systemctl --failed`.
- **Configuration drift** is reported daily by `pg-config-drift.timer`; a failed unit means a live setting no longer matches the derived configuration.
- **Applying a changed setting that needs a restart:** `patronictl edit-config --set postgresql.parameters.<name>=<value>`, then `patronictl restart <scope> <member> --pending`, replicas first, then switch over and restart the old leader. Playbook 03 refuses to re-run over an existing cluster, so it is not the way to change a live setting. Full procedure and measured effect: [Runbooks](runbooks.md), section 4.

---

## Further Reading

- [Runbooks](runbooks.md) — tested step-by-step procedures
- [Patroni Internals](../concepts/patroni-internals.md) — what these commands actually drive
- [pgpool-II](../concepts/pgpool.md) — watchdog and VIP under the hood
- [Troubleshooting](../troubleshooting/troubleshooting.md) — when things go wrong
