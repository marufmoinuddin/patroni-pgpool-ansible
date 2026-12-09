# Production Recommendations

1. **Change the VIP interface** — the playbook defaults to `eth0`; verify with `ip link` and set `vip_interface` accordingly (e.g. `ens3`, `enp1s0`).
2. **Tune failover timing** — the defaults (`ttl: 30`, `loop_wait: 10`) give ~40s failover. For faster failover, lower `ttl` to 15–20s (but keep it comfortably above `loop_wait`).
3. **Set `maximum_lag_on_failover` sensibly** — 1 MB (current default) prevents promoting a far-behind replica; consider 100 MB–1 GB for busy workloads so a slightly-lagged replica can still be promoted.
4. **WAL retention** — the playbook already sets `wal_keep_size: 1GB` (PG 16); no need for the legacy `wal_keep_segments`.
5. **Separate disks** — put `/postgres/data` and `/var/lib/etcd` on dedicated NVMe/SSD storage; etcd is latency-sensitive.
6. **Automate ongoing backups** — play 05 runs the initial `stanza-create` + full backup automatically; schedule the ongoing incremental backups:
   ```bash
   # cron on the backup node
   0 1 * * * sudo -iu postgres pgbackrest --stanza=maruf --type=incr backup
   ```
7. **Test failover monthly** — run the procedures in [FAILOVER_TESTING.md](../troubleshooting/failover-testing.md) on a schedule. A HA cluster you never test is a false promise.
8. **Monitor the monitors** — if you re-enable PMM (play 07, disabled by policy), its alerting should include: Patroni node down, etcd quorum lost, replica lag, backup age, VIP owner changes. Without PMM, use playbook 06's `health_alert_command` hook.
9. **Keep the deployment reproducible** — the whole point of this repo: one `ansible-playbook` run rebuilds the world. Store your customized `hosts` + vars in Git (secrets in Vault).
10. **Backup the etcd data too** — etcd holds the cluster brain. With the current playbooks the keys live under `/<namespace>/<scope>` (e.g. `/percona_lab/maruf/*`); clusters bootstrapped before the `namespace:` fix have them under `/service/<scope>`. Check with `etcdctl get --keys-only --prefix /` and include `etcdctl snapshot save` in the backup strategy.

---

## Further Reading

- [Security](security.md) — password and exposure hardening
- [Resilience](../concepts/resilience.md) — architecture-level hardening (witness etcd, fencing, self-healing)