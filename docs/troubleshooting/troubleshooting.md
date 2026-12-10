# Troubleshooting Common Issues

> **Scope:** The issues most likely to bite you, with causes and fixes. Read the [Operations Guide](../operations/operations.md) first for the daily commands referenced here.

| Issue | Likely Cause | Check / Fix |
|-------|--------------|-------------|
| **Patroni won't start** | etcd not reachable | `systemctl status etcd`, `ETCDCTL_API=3 etcdctl endpoint health`; check `patroni.yml` `etcd3.hosts` (all endpoints are listed now). `ExecStartPre` waits `etcd_wait_timeout` (90s) before giving up |
| **etcd quorum not forming** | Stale data from a previous run | On a FRESH bootstrap only: set `etcd_force_reset: true` in variables.yaml and re-run 02 (it wipes + sets `initial-cluster-state: new`). Never `rm -rf /var/lib/etcd/*` on a healthy cluster |
| **No leader after 2 hosts down** | Expected: 3-node etcd needs a 2/3 majority | That's consensus working correctly. For higher tolerance use `etcd_group: "etcd_nodes"` with 3–5 dedicated witnesses (see [Resilience](../concepts/resilience.md)) |
| **Crashed replica won't recover** | Corrupt data dir or DCS hiccup | `patroni-self-heal.timer` restarts a crashed LOCAL member automatically; for a corrupt data dir run `patronictl -c /etc/patroni/patroni.yml reinit maruf <member>` manually (never auto-reinit) |
| **Patroni won't start after reboot** | Patroni raced etcd at boot | `ExecStartPre=/usr/local/sbin/wait_for_etcd.sh` waits for DCS; check `journalctl -u patroni` and `/var/log/patroni/cluster_health.log` |
| **etcd member fails GPG validation** | Fresh OS missing Percona keys | The RPM installs its own key; the playbook uses `disable_gpg_check: true` for the release RPM |
| **Replicas stuck with lag** | Replication slot missing / WAL removed | `patronictl -c /etc/patroni/patroni.yml list`; check `pg_replication_slots`; a full `pg_basebackup` may be needed |
| **VIP not moving** | keepalived lost quorum or HAProxy is down | `systemctl status keepalived haproxy`; `journalctl -u keepalived`; check the `vrrp_script` in `/etc/keepalived/keepalived.conf` — the VIP follows HAProxy health, not DB leadership |
| **PgBouncer version gate fails at deploy** | Distro archive too old, or a vulnerable release | Debian 12's own pgbouncer is 1.18.0 (predates `[peers]`); ensure the PGDG repo exists (`/usr/share/keyrings/pgdg.gpg` + `apt.postgresql.org`), then `apt install pgbouncer`. Playbook 10 refuses <1.19 and 1.21.0–1.26.0 (CVE-2026-107348) |
| **Cannot connect via VIP** | Access layer down, or wrong port | `ip -4 addr show \| grep 192.168.122.201` (who owns it?), `systemctl status haproxy pgbouncer@txn-1`, then try `:5000` (writes) / `:5001` (reads) / `:5002` (session) — each is a different listener |
| **Logins fail with a wrong password** | `auth_query` chain broken | PgBouncer asks PostgreSQL for the password (`auth_user`/`auth_dbname=postgres`), so check `pgbouncer.get_auth()` exists, `auth_file` is readable by the pgbouncer user, and the role exists |
| **Health monitor reports CRITICAL on access_ports** | A fleet instance or a port is down | `bash /usr/local/sbin/cluster_health.sh`; `systemctl is-active haproxy keepalived pgbouncer@txn-1 pgbouncer@sess-1`; `ss -lnt \| grep -E ':(5000\|5001\|5002\|6432\|6433) '` |
| **pgBackRest fails** | SSH keys / stanza missing | Run `stanza-create` first; `sudo -iu postgres pgbackrest --stanza=maruf info`; check `repo1-host` |
| **PMM not reachable** | Docker port mapping / firewall (only if PMM re-enabled — play 07 is disabled by policy) | Image listens on 8443 internally → map `-p 443:8443`; open 443 on backup node; iptables FORWARD ACCEPT for 443 |
| **`patronictl restart` hangs** | Interactive prompt | Use `patronictl restart maruf --no-wait` (or `-w` to wait) — never run bare in automation |
| **Config drift: live `patroni.yml` no longer matches the repo** | `playbook/03` refuses to re-run over an existing cluster (by design — it would need `fresh_install: true`, which destroys it), so a playbook edit never reaches a running lab | Diff the live file against what the playbook renders, back it up, fix it **surgically** with `sed` (never a YAML round-trip — it would reformat comments and reorder keys), validate with `python3 -c "import yaml; yaml.safe_load(open('/etc/patroni/patroni.yml'))"`, then `systemctl reload patroni` (SIGHUP: **no restart**, so uptime and the soak are preserved). Verified on the lab: removing the R3-deleted pgpool callback, the `pgpool` superuser and a stale `synchronous_mode: true` this way left Patroni uptime intact |
| **Deploy fails on a fresh VM** | Missing EPEL/CRB | `dnf install -y epel-release && dnf config-manager --set-enabled crb` before installing pgBackRest deps |

---

## Further Reading

- [Operations Guide](../operations/operations.md) — the command reference used above
- [Manual Deployment](../deployment/manual.md) — dual-distro path differences (especially the PGDG/PgBouncer version trap)
- [Security](../operations/security.md) — password/auth-related failure modes