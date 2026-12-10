# Operations Guide — Daily Commands

> **Scope:** The commands you will run every day against this cluster, grouped by component.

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
patronictl -c /etc/patroni/patroni.yml restart maruf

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
# Health of the quorum
ETCDCTL_API=3 etcdctl --endpoints=http://192.168.122.150:2379 endpoint health

# Member list
ETCDCTL_API=3 etcdctl --endpoints=http://192.168.122.150:2379 member list

# Inspect Patroni keys
ETCDCTL_API=3 etcdctl --endpoints=http://192.168.122.150:2379 \
  get /percona_lab/maruf --prefix

# Who is the current leader?
ETCDCTL_API=3 etcdctl --endpoints=http://192.168.122.150:2379 \
  get /percona_lab/maruf/leader
```

## Access layer (HAProxy + PgBouncer)

```bash
# Are all five contract ports listening on this node?
ss -lnt | grep -E ':(5000|5001|5002|6432|6433) '

# Fleet and pool status (the admin console is a real database, lowercase)
PGPASSWORD=<postgres> psql -h 127.0.0.1 -p 6432 -U postgres pgbouncer -c 'SHOW POOLS;'
PGPASSWORD=<postgres> psql -h 127.0.0.1 -p 6432 -U postgres pgbouncer -c 'SHOW CONFIG;'

# Which node holds the VIP? (keepalived, independent of DB leadership)
ip -4 addr show | grep 192.168.122.201

# Service logs
journalctl -u haproxy -u pgbouncer@txn-1 -u keepalived -f
```

The health monitor (`cluster_health.sh`) checks the same things every 60 s
and logs `access_ports=5/5 access_svc_down=none` on a healthy node.

## Backups (pgBackRest — backup node)

```bash
# Backup info
sudo -iu postgres pgbackrest --stanza=maruf info

# Full backup
sudo -iu postgres pgbackrest --stanza=maruf --type=full backup

# Incremental backup
sudo -iu postgres pgbackrest --stanza=maruf --type=incr backup

# Restore to a point in time (example)
sudo -iu postgres pgbackrest --stanza=maruf --type=time \
  --target="2026-08-07 12:00:00" restore
```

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

---

## Further Reading

- [Patroni Internals](../concepts/patroni-internals.md) — what these commands actually drive
- [Resilience](../concepts/resilience.md) — self-healing and rejoin behaviour
- [Troubleshooting](../troubleshooting/troubleshooting.md) — when things go wrong
- [Validation](validation.md) — measured failover/recovery numbers