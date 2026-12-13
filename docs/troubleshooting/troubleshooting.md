# Troubleshooting Common Issues

> **Scope:** The issues most likely to bite you, with causes and fixes. Read the [Operations Guide](../operations/operations.md) first for the daily commands referenced here.

| Issue | Likely Cause | Check / Fix |
|-------|--------------|-------------|
| **Patroni won't start** | etcd not reachable | `systemctl status etcd`, `ETCDCTL_API=3 etcdctl endpoint health`; check `patroni.yml` `etcd3.hosts` (all endpoints are listed now). `ExecStartPre` waits `etcd_wait_timeout` (90s) before giving up |
| **etcd quorum not forming** | Stale data from a previous run | On a FRESH bootstrap only: set `etcd_force_reset: true` in variables.yaml and re-run 02 (it wipes + sets `initial-cluster-state: new`). Never `rm -rf /var/lib/etcd/*` on a healthy cluster |
| **No leader after 2 hosts down** | Expected: 3-node etcd needs a 2/3 majority | That's consensus working correctly. For higher tolerance use `etcd_group: "etcd_nodes"` with 3–5 dedicated witnesses (see [Resilience](../concepts/resilience.md)) |
| **Crashed replica won't recover** | Corrupt data dir or DCS hiccup | `patroni-self-heal.timer` restarts a crashed LOCAL member automatically; for a corrupt data dir run `patronictl -c /etc/patroni/patroni.yml reinit pgcluster <member>` manually (never auto-reinit) |
| **Patroni won't start after reboot** | Patroni raced etcd at boot | `ExecStartPre=/usr/local/sbin/wait_for_etcd.sh` waits for DCS; check `journalctl -u patroni` and `/var/log/patroni/cluster_health.log` |
| **etcd member fails GPG validation** | Fresh OS missing Percona keys | The RPM installs its own key; the playbook uses `disable_gpg_check: true` for the release RPM |
| **Replicas stuck with lag** | Replication slot missing / WAL removed | `patronictl -c /etc/patroni/patroni.yml list`; check `pg_replication_slots`; a full `pg_basebackup` may be needed |
| **VIP not moving, or pgpool refuses to start with `has_setuid_bit: command '/usr/sbin/sudo' not found`** | sudoers / capability issues | `sudoers.d/pgpool-vip` entry present? `journalctl -u pgpool` for vip_up/down errors. The VIP commands must start with `/usr/bin/sudo` (a bare `sudo` is prefixed with `if_cmd_path`), and the pgpool systemd drop-in must not set `CapabilityBoundingSet=` (sudo needs SETUID/SETGID). After play 04 the VIP can take up to a minute |
| **Watchdog not forming** | Firewall 9000, auth key mismatch, heartbeat port collision | Open UDP/TCP 9000 (wd_port) and 9694 (heartbeat_port) between nodes; `wd_authkey` identical everywhere; heartbeat_port MUST differ from wd_port; nodes reachable |
| **pgpool rejects config** | Unindexed `wd_*` params | Pgpool 4.5+ requires `wd_port0/1/2` (indexed); remove bare `wd_port`, `wd_authkey`, etc. |
| **Debian pgpool2 missing / wrong version** | PGDG repo not added, or an old native 4.3.5 pin left over | Debian uses PGDG pgpool-II 4.7: ensure `/usr/share/keyrings/pgdg.gpg` + the `apt.postgresql.org` repo exist, remove any `/etc/apt/preferences.d/pgpool2` pin, then `apt install pgpool2=4.7.2-1.pgdg* libpgpoolpcp3=4.7.2-1.pgdg* postgresql-16-pgpool2=4.7.2-1.pgdg*` |
| **Cannot connect via VIP** | VIP on wrong node / pgpool not started | `ip addr` (who owns .200?), `pcp_watchdog_info`, `systemctl status pgpool` |
| **pool_passwd auth fails** (`pool_passwd file does not contain an entry for "<role>"`) | Wrong or stale password in `pool_passwd`, an application role missing from `pgpool_app_users`, or a client address missing from `pool_hba.conf` | Everything is SCRAM ([Authentication](../concepts/authentication.md)). `pool_passwd` holds the real passwords (plain, or AES when `pgpool_encrypt_passwords` is on; the key file must be identical on all nodes). Add application networks to `pgpool_client_subnets` and re-run play 04 |
| **pgBackRest: `do not match the database` / `system-id ... do not match`** | The database was re-bootstrapped; the repository still holds the old stanza (play 05 stops with this message) | If the repository is the right one: `sudo -iu postgres pgbackrest --stanza=<scope> stanza-upgrade` on the backup node, then re-run 05 (old backups stay under the previous db-id) |
| **Writes fail for a minute after PostgreSQL restarted on the Leader** | pgpool detached the primary and `auto_failback` only re-attaches standbys | `pgpool-reattach.timer` must be active (every 5 s); `show pool_nodes` through the VIP; `/var/log/pgpool/reattach.log`; `search_primary_node_timeout` must be short (10) |
| **Standbys stay `down` in `show pool_nodes` after a switchover** | `backend_application_nameN` does not equal the Patroni member name, so `auto_failback` cannot match them | Set it to `db1`/`db2`/`db3` in `pgpool.conf` (play 04 does) and reload pgpool |
| **`remaining connection slots are reserved` on the new primary after a pgpool node lost power** | Half-open connections from the dead node still hold slots | `tcp_keepalives_*` in the PostgreSQL parameters (play 03 sets idle 30 / interval 5 / count 3, reaped in about a minute) and `connection_life_time = 120`; check `select client_addr, count(*) from pg_stat_activity group by 1` |
| **Writes stall about 25 s when a standby dies** | `synchronous_mode: true` waits for exactly one sync standby | Use `synchronous_mode: quorum` (the default); `patronictl show-config` |
| **`pcp_node_info` says `authentication failed for user ...`** | Wrong user (the PostgreSQL role `pgpool_admin` is not the PCP user) or the passfile is unreadable | Use `pcp_user` (default `pgpool_pcp`) and run as `postgres` with `PCPPASSFILE=/etc/pgpool-II/.pcppass` |
| **pgBackRest fails** | SSH keys / stanza missing | Run `stanza-create` first; `sudo -iu postgres pgbackrest --stanza=pgcluster info`; check `repo1-host` |
| **PMM not reachable** | Docker port mapping / firewall (only if PMM re-enabled — play 07 is disabled by policy) | Image listens on 8443 internally → map `-p 443:8443`; open 443 on backup node; iptables FORWARD ACCEPT for 443 |
| **`patronictl restart` hangs** | Interactive prompt | Use `patronictl restart pgcluster --no-wait` (or `-w` to wait) — never run bare in automation |
| **Patroni starts again right after I stopped it** | `patroni-self-heal.timer` restarts a member the DCS still shows as `stopped` (up to the 20 s TTL) | `systemctl stop patroni-self-heal.timer cluster-health.timer` on every DB node before maintenance that stops Patroni; start them afterwards ([Runbooks](../operations/runbooks.md), section 2) |
| **Stopping etcd took the local PostgreSQL down** | The Patroni unit has `Requires=etcd.service` | Expected. Do etcd work on a replica first, never on the leader; Patroni returns once etcd is back ([Runbooks](../operations/runbooks.md), section 7) |
| **Point-in-time restore replayed everything** | Patroni rewrote the `recovery_target_*` settings when it started on the restored data directory | Recover with `pg_ctl` first, then start Patroni on the finished data directory ([Runbooks](../operations/runbooks.md), section 9c) |
| **`03_Configure_Patroni.yml` refuses to run** | By design: it is a bootstrap playbook and an existing install is detected | Change live settings with `patronictl edit-config` ([Runbooks](../operations/runbooks.md), section 4); `fresh_install: true` only to rebuild the cluster |
| **Login through the VIP fails after a password change** | pgpool keeps its own copy of the password in `pool_passwd` | Update the entry on every pgpool node and `pcp_reload_config` ([Runbooks](../operations/runbooks.md), section 10) |
| **New TLS certificate not served by pgpool** | pgpool reads its certificate at start; a reload does not re-read it | Restart pgpool one node at a time, the VIP holder last ([Runbooks](../operations/runbooks.md), section 11) |
| **Deploy fails on a fresh VM** | Missing EPEL/CRB | `dnf install -y epel-release && dnf config-manager --set-enabled crb` before installing pgBackRest deps |

---

## Further Reading

- [Operations Guide](../operations/operations.md) — the command reference used above
- [Manual Deployment](../deployment/manual.md) — dual-distro path differences (especially the Debian pgpool trap)
- [Security](../operations/security.md) — password/auth-related failure modes